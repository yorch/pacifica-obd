"""What the assistant remembers of a conversation.

The browser only sends a conversation id: earlier turns come from here, never from the
client, so nobody can put words in the assistant's mouth. They live in memory for as
long as the server runs, and in the database only if the user turned that on. Only the
text of both sides is kept, already scrubbed, with what this tool showed beside an
answer (its own verdict, a warning); evidence is gathered fresh every turn.
"""

from __future__ import annotations

import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone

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
    #: The danger the user was last shown with an answer that was kept (:func:`danger`).
    #: Not known after a restart, so then it is shown once more.
    shown: tuple | None = None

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

    def add_turn(self, question: str, answer: str, *, asked_at: str | None = None,
                 meta: dict | None = None, unsaved: bool = False) -> None:
        """``unsaved`` marks a turn made with saving off, which stays out of the database."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.messages += [{"role": "user", "content": question, "ts": asked_at or now,
                           "unsaved": unsaved},
                          {"role": "assistant", "content": answer, "ts": now, "meta": meta,
                           "unsaved": unsaved}]
        del self.messages[:-KEPT_MESSAGES]


class ConversationMemory:
    """The conversations of this server run, the least recently used dropped first."""

    def __init__(self, limit: int = 50):
        self._limit = limit
        self._items: OrderedDict[str, Conversation] = OrderedDict()
        # Deleted by the user: a turn that is still running must not bring one back.
        self._deleted: set[str] = set()
        self.cleared = 0       # how often everything was deleted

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

    def forget(self, conversation_id: str) -> None:
        self._items.pop(conversation_id, None)
        self._deleted.add(conversation_id)

    def clear(self) -> None:
        self.cleared += 1
        for conversation_id in list(self._items):
            self.forget(conversation_id)

    def is_deleted(self, conversation: Conversation) -> bool:
        return conversation.id in self._deleted

    @staticmethod
    def from_stored(conversation_id: str, messages: list[dict]) -> Conversation:
        """Continue a conversation of an earlier run. It is not recorded whether that
        one had vehicle data, so assume it did."""
        kept = [{"role": item["role"], "content": str(item["content"] or ""),
                 "ts": item.get("ts"), "meta": item.get("meta")}
                for item in messages if item.get("role") in ("user", "assistant")
                and str(item.get("content") or "").strip()]
        answers = [item for item in kept if item["role"] == "assistant"]
        # The last answer has the verdict that held then, with its date. An older version
        # stored only the text, which may begin with one.
        last = (answers[-1]["meta"] or {}) if answers else {}
        verdict = last["verdict"] if "verdict" in last else next(
            filter(None, (stated_verdict(item["content"]) for item in reversed(answers))), None)
        return Conversation(id=conversation_id, messages=kept[-KEPT_MESSAGES:], vehicle_data=True,
                            verdict=verdict,
                            tokens=sum(estimate_tokens(item["content"]) for item in kept))
