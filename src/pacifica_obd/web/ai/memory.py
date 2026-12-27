"""What the assistant remembers of a conversation.

The browser only sends a conversation id: earlier turns come from here, never from the
client, so nobody can put words in the assistant's mouth. They live in memory for as
long as the server runs, and in the database only if the user turned that on. Only the
text of both sides is kept, already scrubbed; evidence is gathered fresh every turn.
"""

from __future__ import annotations

import uuid
from collections import OrderedDict
from dataclasses import dataclass, field

from pacifica_obd.web.ai.prompts import stated_verdict
from pacifica_obd.web.ai.providers import Message, estimate_tokens

__all__ = ["Conversation", "ConversationMemory"]

#: What goes to the model again: enough for a follow-up, not a bill for the whole past.
WINDOW_MESSAGES, WINDOW_CHARS = 20, 24_000
#: What is kept per conversation.
KEPT_MESSAGES = 400


@dataclass
class Conversation:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    messages: list[dict] = field(default_factory=list)
    tokens: int = 0
    #: True once vehicle data was part of it, so its text may repeat some.
    vehicle_data: bool = False
    #: A session the user chose, which follow-up questions are still about.
    session_id: int | None = None
    #: The last verdict of this tool in it: later answers may not play it down.
    verdict: dict | None = None

    def window(self) -> list[Message]:
        """The latest turns that fit, starting with a question."""
        out: list[Message] = []
        used = 0
        for item in reversed(self.messages[-WINDOW_MESSAGES:]):
            used += len(item["content"])
            if used > WINDOW_CHARS:
                break
            out.insert(0, Message(role=item["role"], content=item["content"]))
        while out and out[0].role != "user":
            out.pop(0)
        return out

    def add_turn(self, question: str, answer: str) -> None:
        self.messages += [{"role": "user", "content": question},
                          {"role": "assistant", "content": answer}]
        del self.messages[:-KEPT_MESSAGES]


class ConversationMemory:
    """The conversations of this server run, the least recently used dropped first."""

    def __init__(self, limit: int = 50):
        self._limit = limit
        self._items: OrderedDict[str, Conversation] = OrderedDict()

    def get(self, conversation_id: str | None) -> Conversation | None:
        found = self._items.get(conversation_id or "")
        if found is not None:
            self._items.move_to_end(found.id)
        return found

    def keep(self, conversation: Conversation) -> None:
        self._items[conversation.id] = conversation
        self._items.move_to_end(conversation.id)
        while len(self._items) > self._limit:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()

    @staticmethod
    def from_stored(conversation_id: str, messages: list[dict]) -> Conversation:
        """Continue a conversation of an earlier run. It is not recorded whether that
        one had vehicle data, so assume it did."""
        kept = [{"role": item["role"], "content": str(item["content"] or "")}
                for item in messages if item.get("role") in ("user", "assistant")
                and str(item.get("content") or "").strip()]
        return Conversation(id=conversation_id, messages=kept[-KEPT_MESSAGES:], vehicle_data=True,
                            verdict=next(filter(None, (
                                stated_verdict(item["content"]) for item in reversed(kept)
                                if item["role"] == "assistant")), None),
                            tokens=sum(estimate_tokens(item["content"]) for item in kept))
