"""Provider protocol, neutral event types and the registry (design §5.3).

Two native adapters cover every provider the brief names:

* :mod:`pacifica_obd.web.ai.openai_compat` — any endpoint that speaks the
  ``/v1/chat/completions`` shape. That includes the big hosted APIs, the
  OpenAI-compatible endpoint of a certain search-and-cloud vendor, and every
  local server (runtime on ``127.0.0.1:11434/v1``, desktop runners, vLLM, …).
  ``base_url`` is a first-class setting.
* :mod:`pacifica_obd.web.ai.anthropic` — a native Messages-API adapter.

:mod:`pacifica_obd.web.ai.fake` replays deterministic output for tests and for
offline demos. There is **no silent fallback**: the model id is explicit.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol, runtime_checkable

from pacifica_obd.web.ai import presets as _presets

__all__ = [
    "ModelInfo", "Message", "ToolSpec", "ChatRequest",
    "Token", "ToolCall", "ToolResult", "Usage", "Done", "ProviderError", "Event",
    "Provider", "PROVIDERS", "build_provider", "map_http_error", "estimate_tokens",
    "effective_model", "config_base_url", "HttpProvider", "Turn", "finish_reason",
    "iter_sse_data", "retry_backoff", "read_capped", "MAX_MODELS",
]


@dataclass(frozen=True)
class ModelInfo:
    id: str
    label: str
    context: int = 0
    supports_tools: bool = False
    local: bool = False


@dataclass(frozen=True)
class Message:
    role: str  # "user" | "assistant" | "tool"
    content: str
    tool_call_id: str | None = None
    name: str | None = None
    tool_calls: tuple = ()


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict

    def as_json(self) -> dict:
        return {"name": self.name, "description": self.description,
                "parameters": self.parameters}


@dataclass
class ChatRequest:
    model: str
    system: str
    messages: list[Message]
    tools: list[ToolSpec] = field(default_factory=list)
    temperature: float | None = None
    max_output_tokens: int | None = None
    #: False: answer in words. The tools are still described, because a provider may
    #: refuse a history that contains tool calls without them.
    allow_tool_calls: bool = True


@dataclass(frozen=True)
class Token:
    text: str


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict


@dataclass(frozen=True)
class ToolResult:
    id: str
    summary: str
    untrusted: bool = True
    data: dict | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    usd_estimate: float = 0.0
    cache_read_tokens: int = 0


@dataclass(frozen=True)
class Done:
    reason: str = "stop"
    tool_calls: tuple = ()


#: What the providers call it -> what the app calls it.
_FINISH_REASONS = {
    "end_turn": "stop", "stop_sequence": "stop", "eos": "stop",
    "max_tokens": "length", "max_output_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls", "function_call": "tool_calls",
    "refusal": "content_filter",
}


def finish_reason(raw: str | None) -> str:
    """One vocabulary for why an answer ended.

    ``stop`` is the only one that means the answer is whole; ``length``,
    ``tool_calls``, ``content_filter``, ``incomplete`` (the connection ended first),
    ``budget``, ``rate_limit``, ``cancelled`` and ``error`` all mean it is not.
    """
    text = str(raw or "incomplete").lower()
    return _FINISH_REASONS.get(text, text)


class ProviderError(Exception):
    """A normalised provider failure (never contains a key; see :mod:`keys`).

    ``code`` is a stable machine string: ``auth``, ``rate_limit``, ``timeout``,
    ``network``, ``bad_request``, ``context_length``, ``unavailable``,
    ``cancelled``, ``budget`` or ``internal``.
    """

    def __init__(self, code: str, message: str, *, retry_after_s: int | None = None,
                 status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s
        self.status = status

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message,
                "retry_after_s": self.retry_after_s}


Event = Token | ToolCall | ToolResult | Usage | Done | ProviderError


@runtime_checkable
class Provider(Protocol):
    id: str
    label: str
    requires_key: bool
    local: bool

    async def list_models(self) -> list[ModelInfo]: ...

    def stream(self, req: ChatRequest) -> AsyncIterator[Event]: ...

    async def aclose(self) -> None: ...


# --------------------------------------------------------------------------- #
# error mapping (shared by both adapters and unit-tested directly)
# --------------------------------------------------------------------------- #
_RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504, 529}


def map_http_error(status: int, body: str, *, retry_after: int | None = None) -> ProviderError:
    """Map an HTTP status onto a typed :class:`ProviderError`.

    The provider's response body is **never** used as the public message: it is
    arbitrary text that can quote the credential or the request. But "the provider
    rejected the request" is useless when the real reason is a parameter the model
    no longer accepts, so the body is *inspected* for a few known, safe signals and
    turned into a fixed, actionable sentence.
    """
    lowered = (body or "").lower()

    if status in (401, 403):
        return ProviderError("auth", "the provider rejected the key or permissions",
                             status=status)
    if status == 429:
        return ProviderError("rate_limit", "the provider is rate limiting requests",
                             retry_after_s=retry_after, status=status)
    if status == 404:
        return ProviderError("bad_request", "the provider has no such model or path",
                             status=status)
    if status in (400, 422):
        if "temperature" in lowered and any(
                word in lowered for word in ("deprecat", "unsupported",
                                             "not supported", "not allowed")):
            return ProviderError(
                "bad_request",
                "this model no longer accepts a temperature setting — clear the "
                "temperature (leave it blank) and test again",
                status=status)
        if "max_tokens" in lowered or "max output" in lowered:
            return ProviderError(
                "bad_request", "the provider rejected the output-token limit",
                status=status)
        if "model" in lowered and any(
                word in lowered for word in ("not found", "does not exist",
                                             "unknown", "invalid", "no such")):
            return ProviderError(
                "bad_request",
                "the provider does not recognise this model id — open the model "
                "list and pick one it offers",
                status=status)
        if "context" in lowered and ("length" in lowered or "token" in lowered):
            return ProviderError("context_length",
                                 "the request exceeded the model's context window",
                                 status=status)
        return ProviderError("bad_request", "the provider rejected the request",
                             status=status)
    if status in _RETRYABLE or status >= 500:
        return ProviderError("unavailable", f"the provider failed (HTTP {status})",
                             retry_after_s=retry_after, status=status)
    return ProviderError("internal", f"provider error {status}", status=status)


def temperature_rejected(status: int, body: str) -> bool:
    """True when a 400 names ``temperature``: newer models reject it outright."""
    lowered = (body or "").lower()
    return status in (400, 422) and "temperature" in lowered


def estimate_tokens(text: str) -> int:
    """A cheap, deterministic fallback when a provider reports no usage (~4 char/token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


#: Codes a transport may retry when nothing has been emitted yet.
RETRYABLE_CODES = frozenset({"timeout", "network", "unavailable", "rate_limit"})
MAX_BACKOFF_S = 2.0

#: Hard caps so a hostile or broken endpoint cannot exhaust memory. A chat turn
#: that legitimately exceeds these is pathological; failing closed is safer.
MAX_SSE_BYTES = 16 * 1024 * 1024
MAX_SSE_LINE_BYTES = 2 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 64 * 1024
MAX_MODELS = 2000


async def iter_sse_data(response, *, max_bytes: int = MAX_SSE_BYTES,
                        max_line: int = MAX_SSE_LINE_BYTES):
    """Yield the concatenated ``data:`` payload of each SSE event on ``response``.

    Parsed from raw **bytes** so the byte budget is enforced *before* a line is
    buffered: ``response.aiter_lines()`` would itself accumulate an unterminated
    line without limit, so this splits lines from bounded chunks instead. Per the
    SSE spec several ``data:`` lines in one event join with a newline; blank lines
    delimit events; ``:`` comment lines are ignored.
    """
    data_lines: list[str] = []
    buffer = b""
    total = 0

    def feed(line: bytes):
        text = line.decode("utf-8", "replace").rstrip("\r")
        if text == "":
            return "\n".join(data_lines) if data_lines else None
        if text.startswith(":"):
            return None
        field, _, value = text.partition(":")
        if field == "data":
            data_lines.append(value[1:] if value.startswith(" ") else value)
        return None

    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ProviderError("unavailable", "the provider sent an oversized stream")
        buffer += chunk
        while True:
            newline = buffer.find(b"\n")
            if newline == -1:
                break
            line, buffer = buffer[:newline], buffer[newline + 1:]
            if len(line) > max_line:
                raise ProviderError("unavailable",
                                    "the provider sent an oversized stream")
            event = feed(line)
            if event is not None:
                data_lines = []
                yield event
        if len(buffer) > max_line:
            raise ProviderError("unavailable", "the provider sent an oversized stream")
    if buffer:
        event = feed(buffer)
        if event is not None:
            yield event
    if data_lines:
        yield "\n".join(data_lines)


async def read_capped(response, limit: int = MAX_ERROR_BODY_BYTES) -> bytes:
    """Read at most ``limit`` bytes of a response (never buffer an unbounded body).

    Used for HTTP error bodies: the body is only inspected to classify the error
    and is never returned to a client, so truncating it is safe.
    """
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        remaining = limit - total
        if remaining <= 0:
            break
        chunks.append(chunk[:remaining])
        total += len(chunk)
        if total >= limit:
            break
    return b"".join(chunks)


def retry_backoff(error: "ProviderError", attempt: int) -> float:
    """Seconds to wait before retry number ``attempt`` (1-based), capped."""
    if getattr(error, "retry_after_s", None):
        return float(min(max(int(error.retry_after_s), 0), MAX_BACKOFF_S))
    return min(0.5 * (2 ** (max(1, attempt) - 1)), MAX_BACKOFF_S)


# --------------------------------------------------------------------------- #
# what both HTTP adapters share
# --------------------------------------------------------------------------- #
DEFAULT_TIMEOUT_S = 120.0
MAX_MODELS_BODY_BYTES = 4 * 1024 * 1024
#: Retried only when nothing has been emitted yet, so a retry can never duplicate a
#: token the client already saw.
_MAX_ATTEMPTS = 2


@dataclass
class Turn:
    """What one streamed response has said so far."""

    calls: dict[int, dict] = field(default_factory=dict)
    usage: Usage | None = None
    finish: str | None = None
    produced: bool = False   # any text or tool call at all
    terminal: bool = False   # the provider said the answer was finished
    ended: bool = False      # nothing more will follow, so stop reading

    def call(self, index) -> dict:
        self.produced = True
        return self.calls.setdefault(int(index or 0), {"id": None, "name": "", "args": ""})

    def tool_calls(self) -> tuple[ToolCall, ...]:
        """The complete calls. One from a stream that broke off is not trusted."""
        out = []
        for index in sorted(self.calls) if self.terminal else ():
            slot = self.calls[index]
            if not slot["name"]:
                continue
            try:
                args = json.loads(slot["args"] or "{}")
            except ValueError:
                args = {"_raw": slot["args"]}
            out.append(ToolCall(id=slot["id"] or f"call_{index}", name=slot["name"],
                                args=args if isinstance(args, dict) else {"value": args}))
        return tuple(out)


class HttpProvider:
    """Client, retries, error mapping and the stream loop. A subclass only translates."""

    id = ""
    label = ""
    requires_key = True
    supports_model_discovery = True
    default_base_url = "https://api.example.invalid"
    chat_path = ""
    models_path = ""

    def __init__(self, config, *, key: str | None = None, transport=None):
        # The preset id (e.g. "openai", "ollama") is what the UI and the rate
        # limiter think in; the wire format is an implementation detail.
        self.id = str(getattr(config, "provider", None) or type(self).id)
        self.model = effective_model(config)
        self.base_url = config_base_url(config, self.default_base_url)
        self.key = key
        self.local = bool(getattr(config, "is_local", lambda: False)())
        self._transport = transport
        self._client = None

    # -- the translation, per wire format ----------------------------------
    def _headers(self) -> dict:
        raise NotImplementedError

    def _payload(self, req: ChatRequest) -> dict:
        raise NotImplementedError

    def _read_chunk(self, chunk: dict, turn: Turn) -> str:
        """Fold one event into ``turn`` and return the text it carried, if any."""
        raise NotImplementedError

    def _adjust(self, payload: dict, status: int, body: str) -> bool:
        """Drop or rename a parameter this model refuses; True if it is worth a retry."""
        if temperature_rejected(status, body) and "temperature" in payload:
            del payload["temperature"]
            return True
        return False

    # -- transport ---------------------------------------------------------
    async def _client_(self):
        import httpx

        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(DEFAULT_TIMEOUT_S, connect=10.0),
                transport=self._transport,
                # A model on this machine must be reached directly: through
                # HTTP_PROXY the vehicle data would leave it.
                trust_env=not self.local,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    async def _model_rows(self) -> list[dict]:
        """The ``data`` rows of the model list; a typed error for anything else."""
        client = await self._client_()
        try:
            async with client.stream("GET", self.base_url + self.models_path,
                                     headers=self._headers()) as response:
                if response.status_code >= 400:
                    body = (await read_capped(response)).decode("utf-8", "replace")
                    raise map_http_error(response.status_code, body)
                raw = await read_capped(response, limit=MAX_MODELS_BODY_BYTES)
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 - httpx errors → typed provider error
            raise _transport_error(exc) from exc
        try:
            payload = json.loads(raw or b"{}")
        except ValueError as exc:
            raise ProviderError("bad_request", "the provider returned no model list") from exc
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise ProviderError("bad_request", "the provider returned no model list")
        return [row for row in rows[:MAX_MODELS] if isinstance(row, dict) and row.get("id")]

    async def stream(self, req: ChatRequest) -> AsyncIterator[Event]:
        payload = self._payload(req)
        client = await self._client_()
        emitted = False
        attempt = 1
        while True:
            turn = Turn()
            try:
                async with client.stream("POST", self.base_url + self.chat_path,
                                         json=payload, headers=self._headers()) as response:
                    if response.status_code >= 400:
                        body = (await read_capped(response)).decode("utf-8", "replace")
                        if self._adjust(payload, response.status_code, body):
                            continue
                        raise map_http_error(response.status_code, body,
                                             retry_after=_retry_after(response))
                    async for data in iter_sse_data(response):
                        if data.strip() == "[DONE]":
                            turn.terminal = True
                            break
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        text = self._read_chunk(chunk, turn)
                        if text:
                            turn.produced = emitted = True
                            yield Token(text)
                        if turn.ended:
                            break
                if not turn.terminal and not turn.produced:
                    # A 200 that carried no events is not a successful empty answer;
                    # it is a broken endpoint or a proxy's sign-in page.
                    raise ProviderError(
                        "bad_request", "the provider returned a response that is not a chat stream")
                break
            except Exception as exc:  # noqa: BLE001
                error = exc if isinstance(exc, ProviderError) else _transport_error(exc)
                if attempt >= _MAX_ATTEMPTS or emitted or error.code not in RETRYABLE_CODES:
                    raise error from (None if error is exc else exc)
                await asyncio.sleep(retry_backoff(error, attempt))
                attempt += 1

        calls = turn.tool_calls()
        if turn.usage is not None:
            yield turn.usage
        if calls:
            yield Done(reason="tool_calls", tool_calls=calls)
        else:
            yield Done(reason=(turn.finish or "stop") if turn.terminal else "incomplete")


def _retry_after(response) -> int | None:
    try:
        return int(float(response.headers.get("retry-after") or ""))
    except (TypeError, ValueError, OverflowError):
        return None


def _transport_error(exc: Exception) -> ProviderError:
    import httpx

    if isinstance(exc, httpx.TimeoutException):
        return ProviderError("timeout", "the provider timed out")
    return ProviderError("network", "could not reach the provider")


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #
#: preset id -> label. The set of provider ids the API accepts is exactly the
#: preset registry (see :mod:`pacifica_obd.web.ai.presets`).
PROVIDERS: dict[str, str] = {pid: p.label for pid, p in _presets.PRESETS.items()}

#: Kept for backwards compatibility; the live defaults live in the preset rows.
DEFAULT_BASE_URLS = {pid: p.default_base_url for pid, p in _presets.PRESETS.items()}


def effective_model(config) -> str:
    """The model the adapters should send for ``config`` (config wins, then preset)."""
    getter = getattr(config, "effective_model", None)
    if callable(getter):
        return getter()
    model = (getattr(config, "model", "") or "").strip()
    if model:
        return model
    found = _presets.preset(getattr(config, "provider", None))
    return found.default_model if found else ""


def config_base_url(config, fallback: str = "") -> str:
    """The base URL a config points at, or the preset default, or ``fallback``.

    Prefers an explicit ``config.url()`` (which knows the preset) but tolerates a
    plain object that only carries ``base_url`` — the adapters are constructed
    with the latter in a couple of unit tests.
    """
    url = getattr(config, "base_url", None)
    if not url:
        getter = getattr(config, "url", None)
        if callable(getter):
            try:
                url = getter()
            except Exception:  # noqa: BLE001 - never let a bad config crash a build
                url = None
    if not url:
        url = _presets.default_base_url(getattr(config, "provider", None)) or fallback
    return str(url or "").rstrip("/")


def build_provider(config, key: str | None = None, *, transport=None):
    """Construct the configured provider, or raise :class:`ProviderError`.

    ``transport`` is an optional ``httpx.AsyncBaseTransport`` (tests use it to
    point an adapter at a local mock without a socket).
    """
    provider_id = (getattr(config, "provider", None) or "").strip()
    if not provider_id:
        raise ProviderError("bad_request", "no provider is configured")
    found = _presets.preset(provider_id)
    if found is None:
        raise ProviderError("bad_request", f"unknown provider: {provider_id!r}")
    if found.format == _presets.FAKE_FORMAT:
        from pacifica_obd.web.ai.fake import FakeProvider

        return FakeProvider(model=effective_model(config) or "fake-1")
    if found.format == _presets.OPENAI_COMPAT_FORMAT:
        from pacifica_obd.web.ai.openai_compat import OpenAICompatProvider

        return OpenAICompatProvider(config, key=key, transport=transport)
    if found.format == _presets.ANTHROPIC_FORMAT:
        from pacifica_obd.web.ai.anthropic import AnthropicProvider

        return AnthropicProvider(config, key=key, transport=transport)
    raise ProviderError("bad_request", f"unknown provider: {provider_id!r}")


# Kept so a caller can ask whether an async factory exists without importing the
# adapter modules (both are optional to the base install).
def provider_is_async(provider) -> bool:
    return inspect.isasyncgenfunction(getattr(provider, "stream", None)) or hasattr(
        provider, "stream"
    )
