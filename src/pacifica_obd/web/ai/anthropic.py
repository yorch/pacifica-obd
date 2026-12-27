"""Native Messages-API adapter (design §5.3).

A second wire shape lives here so the rest of the app stays vendor-neutral: tools
map to ``input_schema``, tool results map to ``tool_result`` content blocks, and
the static system prompt carries a cache hint. An in-band ``error`` event raises
rather than ending "successfully".
"""

from __future__ import annotations

from pacifica_obd.web.ai.providers import (
    ChatRequest,
    HttpProvider,
    ModelInfo,
    ProviderError,
    Turn,
    Usage,
)

__all__ = ["AnthropicProvider"]

API_VERSION = "2023-06-01"

#: Cap the listed models so a huge catalogue cannot bloat a form.
MODEL_LIST_LIMIT = 200


class AnthropicProvider(HttpProvider):
    id = "anthropic"
    label = "Anthropic Messages API"
    chat_path = "/v1/messages"
    models_path = "/v1/models"

    def _headers(self) -> dict:
        headers = {"content-type": "application/json", "accept": "text/event-stream",
                   "anthropic-version": API_VERSION}
        if self.key:
            headers["x-api-key"] = self.key
        return headers

    async def list_models(self) -> list[ModelInfo]:
        """The account's models. Fails like any other request, so that a connection
        test cannot pass with a wrong key or without a network."""
        return [ModelInfo(str(row["id"]), str(row.get("display_name") or row["id"]),
                          context=int(row.get("max_input_tokens") or 0)
                          if isinstance(row.get("max_input_tokens"), int) else 0,
                          supports_tools=True, local=self.local)
                for row in (await self._model_rows())[:MODEL_LIST_LIMIT]]

    def _payload(self, req: ChatRequest) -> dict:
        payload = {"model": req.model or self.model, "messages": self._messages(req),
                   "max_tokens": req.max_output_tokens or 1024, "stream": True}
        if req.system:
            payload["system"] = [{"type": "text", "text": req.system,
                                  "cache_control": {"type": "ephemeral"}}]
        if req.temperature is not None:
            payload["temperature"] = req.temperature
        if req.tools:
            payload["tools"] = [
                {"name": tool.name, "description": tool.description,
                 "input_schema": tool.parameters}
                for tool in req.tools
            ]
            if not req.allow_tool_calls:
                payload["tool_choice"] = {"type": "none"}
        return payload

    def _read_chunk(self, chunk: dict, turn: Turn) -> str:
        kind = chunk.get("type")
        if kind == "message_start":
            raw = (chunk.get("message") or {}).get("usage") or {}
            turn.usage = Usage(
                input_tokens=int(raw.get("input_tokens") or 0)
                + int(raw.get("cache_creation_input_tokens") or 0),
                cache_read_tokens=int(raw.get("cache_read_input_tokens") or 0))
        elif kind == "content_block_start":
            block = chunk.get("content_block") or {}
            if block.get("type") == "tool_use":
                slot = turn.call(chunk.get("index"))
                slot["id"], slot["name"] = block.get("id"), str(block.get("name") or "")
        elif kind == "content_block_delta":
            delta = chunk.get("delta") or {}
            if delta.get("type") == "text_delta":
                return str(delta.get("text") or "")
            if delta.get("type") == "input_json_delta":
                turn.call(chunk.get("index"))["args"] += str(delta.get("partial_json") or "")
        elif kind == "message_delta":
            raw = chunk.get("usage") or {}
            before = turn.usage or Usage()
            # The cached-input count normally comes only with message_start.
            turn.usage = Usage(
                input_tokens=before.input_tokens,
                output_tokens=int(raw.get("output_tokens") or 0),
                cache_read_tokens=int(raw.get("cache_read_input_tokens")
                                      or before.cache_read_tokens))
            turn.finish = (chunk.get("delta") or {}).get("stop_reason") or turn.finish
        elif kind == "error":
            raise _stream_error(chunk.get("error") or {})
        elif kind == "message_stop":
            turn.terminal = turn.ended = True
        return ""

    def _messages(self, req: ChatRequest) -> list[dict]:
        messages: list[dict] = []
        for message in req.messages:
            if message.role == "tool":
                block = {"type": "tool_result", "tool_use_id": message.tool_call_id,
                         "content": message.content}
                last = messages[-1] if messages else None
                # The results of one round belong in one message.
                if last and last["role"] == "user" and isinstance(last["content"], list):
                    last["content"].append(block)
                else:
                    messages.append({"role": "user", "content": [block]})
            elif message.role == "assistant" and message.tool_calls:
                content = [{"type": "text", "text": message.content}] if message.content else []
                content += [{"type": "tool_use", "id": call.get("id") or call.get("name"),
                             "name": call.get("name"), "input": call.get("args") or {}}
                            for call in message.tool_calls]
                messages.append({"role": "assistant", "content": content})
            else:
                messages.append({"role": message.role, "content": message.content})
        return messages


def _stream_error(error: dict) -> ProviderError:
    """Map an in-band error event without echoing its text."""
    code = str(error.get("type") or error.get("code") or "").lower()
    if "overloaded" in code or "rate" in code:
        return ProviderError("rate_limit", "the provider is rate limiting requests")
    if "auth" in code or "permission" in code:
        return ProviderError("auth", "the provider rejected the key or permissions")
    return ProviderError("unavailable", "the provider reported an error")
