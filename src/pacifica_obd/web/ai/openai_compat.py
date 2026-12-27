"""OpenAI-compatible chat adapter (design §5.3).

One translation covers a hosted ``/v1/chat/completions`` endpoint *and* every
local server that speaks the same shape. ``base_url`` is therefore a first-class
setting: point it at a loopback server and no vehicle data leaves the machine.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit

from pacifica_obd.web.ai.providers import (
    ChatRequest,
    HttpProvider,
    ModelInfo,
    ProviderError,
    Turn,
    Usage,
)

__all__ = ["OpenAICompatProvider"]

#: The vendor's own API. Compatible servers lag behind it: they may reject the usage
#: option and know only the older name of the output limit.
_VENDOR_HOST = "api.openai.com"


class OpenAICompatProvider(HttpProvider):
    id = "openai_compat"
    label = "OpenAI-compatible chat API"
    default_base_url = "https://api.example.invalid/v1"
    chat_path = "/chat/completions"
    models_path = "/models"

    def _headers(self) -> dict:
        headers = {"content-type": "application/json", "accept": "text/event-stream"}
        if self.key:
            headers["authorization"] = f"Bearer {self.key}"
        return headers

    async def list_models(self) -> list[ModelInfo]:
        models = []
        for row in await self._model_rows():
            try:
                context = int(row.get("context_length") or 0)
            except (TypeError, ValueError, OverflowError):
                context = 0
            models.append(ModelInfo(str(row["id"]), str(row["id"]),
                                    context=context, supports_tools=True, local=self.local))
        return models

    def _payload(self, req: ChatRequest) -> dict:
        vendor = urlsplit(self.base_url).hostname == _VENDOR_HOST
        payload = {"model": req.model or self.model, "messages": self._messages(req),
                   "stream": True}
        if req.temperature is not None:
            payload["temperature"] = req.temperature
        if req.max_output_tokens:
            payload["max_completion_tokens" if vendor else "max_tokens"] = req.max_output_tokens
        if req.tools:
            payload["tools"] = [
                {"type": "function",
                 "function": {"name": tool.name, "description": tool.description,
                              "parameters": tool.parameters}}
                for tool in req.tools
            ]
            if not req.allow_tool_calls:
                payload["tool_choice"] = "none"
        if vendor:
            payload["stream_options"] = {"include_usage": True}
        return payload

    def _adjust(self, payload: dict, status: int, body: str) -> bool:
        # A gateway in front of a reasoning model passes on its demand for the newer
        # name. Asked once: the old name is gone afterwards.
        if status in (400, 422) and "max_tokens" in payload and "max_completion_tokens" in body:
            payload["max_completion_tokens"] = payload.pop("max_tokens")
            return True
        return super()._adjust(payload, status, body)

    def _read_chunk(self, chunk: dict, turn: Turn) -> str:
        if chunk.get("error"):
            raise _stream_error(chunk)
        raw = chunk.get("usage")
        if isinstance(raw, dict):
            turn.usage = Usage(input_tokens=int(raw.get("prompt_tokens") or 0),
                               output_tokens=int(raw.get("completion_tokens") or 0))
        text = ""
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            text += str(delta.get("content") or "")
            for tool in delta.get("tool_calls") or []:
                slot = turn.call(tool.get("index"))
                function = tool.get("function") or {}
                slot["id"] = str(tool["id"]) if tool.get("id") else slot["id"]
                slot["name"] += str(function.get("name") or "")
                slot["args"] += str(function.get("arguments") or "")
            if choice.get("finish_reason"):
                turn.finish = str(choice["finish_reason"])
                turn.terminal = True
        return text

    def _messages(self, req: ChatRequest) -> list[dict]:
        messages: list[dict] = []
        if req.system:
            messages.append({"role": "system", "content": req.system})
        for message in req.messages:
            if message.role == "tool":
                messages.append({"role": "tool", "tool_call_id": message.tool_call_id,
                                 "name": message.name, "content": message.content})
            elif message.role == "assistant" and message.tool_calls:
                messages.append({
                    "role": "assistant", "content": message.content or None,
                    "tool_calls": [
                        {"id": call.get("id") or call.get("name"), "type": "function",
                         "function": {"name": call.get("name"),
                                      "arguments": json.dumps(call.get("args") or {})}}
                        for call in message.tool_calls
                    ],
                })
            else:
                messages.append({"role": message.role, "content": message.content})
        return messages


def _stream_error(chunk: dict) -> ProviderError:
    """Map an in-band ``{"error": {...}}`` chunk without echoing its text."""
    err = chunk.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("type") or "").lower()
    else:
        code = str(err or "").lower()
    if "context" in code and ("length" in code or "token" in code):
        return ProviderError("context_length", "the request exceeded the model's context window")
    if "rate" in code or "quota" in code:
        return ProviderError("rate_limit", "the provider is rate limiting requests")
    if "auth" in code or "key" in code:
        return ProviderError("auth", "the provider rejected the key or permissions")
    return ProviderError("unavailable", "the provider reported an error")
