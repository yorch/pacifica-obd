"""The checks around every write, shared by the CLI, the TUI and the web app.

``2E`` (write a DID) and ``31`` (routine) happen in two steps, and so does clearing
codes (:func:`obd_generic.clear_evidence`, :func:`obd_generic.clear_reviewed`):

* **preview**: the module must answer in an extended session, and a DID's current value
  must be readable. The person sees that value and the exact bytes. Nothing is changed;
* **execute**: in one go, read the value again, refuse if it changed, check that the
  confirmation still stands, and send once.

A front end adds only how it asks. No printing here.
"""

from __future__ import annotations

import time
from typing import Callable

from pacifica_obd.adapter import AdapterError
from pacifica_obd.diag_session import HOLD_LIMIT_S, Session, SessionKeeper
from pacifica_obd.uds import read_did, read_wait, routine_control, write_did

#: A confirmation counts for this long after the preview it is about.
CONFIRM_TTL_S = 120.0

#: A log that is on but takes no entry stops a write, as it stops clearing codes.
NOT_SAVED = ("the review could not be saved in the log, so nothing was sent. Free the log "
             "database, or use --no-log to continue without a record")


class ConfirmationExpired(AdapterError):
    """The confirmation came too late, or for a connection that is gone. Nothing was sent."""


def confirmation(clock=time.monotonic) -> Callable[[], None]:
    """Start the clock at a preview; the result raises once the confirmation is too old."""
    deadline = clock() + CONFIRM_TTL_S

    def authorize() -> None:
        if clock() >= deadline:
            raise ConfirmationExpired(
                f"the confirmation is older than {CONFIRM_TTL_S:.0f} seconds; nothing was sent. "
                "Look at the current state again")

    return authorize


class OperationCancelled(RuntimeError):
    """The client went away (or the job timed out) before anything was sent."""


def ensure_live(cancel) -> None:
    """Refuse to *begin* an irreversible step once the job is cancelled.

    A job cancelled while blocked in session setup would otherwise still reach
    ``2E``/``31``/``27 <key>`` after its HTTP response timed out. Checked
    immediately before the transmit, not only at the start.
    """
    if cancel is not None and cancel.is_set():
        raise OperationCancelled("cancelled before the operation was sent")


def _open(adapter, bus: str, module, timeout_ms: int, cancel
          ) -> tuple[SessionKeeper, Session]:
    """The module in an extended session, reusing one that is still open.

    A module that was just unlocked is kept that way while the user types the next
    confirmation; opening a new session would lock it again.
    """
    ensure_live(cancel)
    keeper = SessionKeeper.wrap(adapter)
    session = keeper.open(bus, module, timeout_ms=timeout_ms)
    if session.unlocked_level is not None:
        keeper.hold()
    ensure_live(cancel)
    return keeper, session


def _read_current(keeper, session: Session, did: int, timeout_ms: int) -> tuple[str | None, str]:
    record = read_did(keeper, did, read_wait(timeout_ms), expect_header=session.response_id)
    status = record["status"]
    return (record.get("hex") if status == "ok" else None), status


def _unlock_ended(session: Session, expected_level: int | None) -> dict | None:
    """The refusal if the module was unlocked at the review and is not any more."""
    if expected_level is None or session.unlocked_level == expected_level:
        return None
    return {"sent": False, "status": "confirm_stale", "current": None,
            "reason": "the unlock ended before the confirmation; nothing was sent. Unlock the "
                      f"module again, and confirm within {HOLD_LIMIT_S:.0f} seconds"}


def preview_write_did(adapter, *, bus: str, module, did: int, data: str,
                      timeout_ms: int = 100, cancel=None) -> dict:
    """The current value and the exact bytes of a ``2E`` write. Writes nothing.

    A DID whose current value cannot be read is **refused**: a transient read
    failure must not silently disable the check that nothing changed since.
    """
    keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    current, status = _read_current(keeper, session, did, timeout_ms)
    ensure_live(cancel)
    if current is None:
        raise AdapterError(
            f"could not read the current value of DID {did:04X} on module "
            f"{session.request_id} ({status}); refusing a blind write")
    return {"module": session.request_id, "bus": bus, "did": "%04X" % did, "data": data,
            "request": "2E%04X%s" % (did, data), "service": "2E", "current": current,
            "current_status": status, "response_id": session.response_id,
            "unlocked_level": session.unlocked_level, "sent": False}


def preview_routine(adapter, *, bus: str, module, rid: int, sub: int, data: str,
                    timeout_ms: int = 100, cancel=None) -> dict:
    """The exact bytes of a ``31`` routine, on a module proven to answer."""
    _keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    return {"module": session.request_id, "bus": bus, "routine": "%04X" % rid, "sub": sub,
            "data": data, "request": "31%02X%04X%s" % (sub, rid, data), "service": "31",
            "current": None, "response_id": session.response_id,
            "unlocked_level": session.unlocked_level, "sent": False}


def execute_write_did(adapter, *, bus: str, module, did: int, data: str, timeout_ms: int = 100,
                      expected_current: str | None = None, expected_level: int | None = None,
                      cancel=None,
                      authorize: Callable[[], object] | None = None) -> dict:
    """Send a reviewed ``2E`` write once; refuses if the current value changed.

    ``expected_level`` is the preview's ``unlocked_level``: an unlock that ended since
    then is a refusal too.

    ``authorize`` raises if the confirmation is no longer valid. It is called last,
    because the setup and the re-read can outlast it.

    The value is re-read in the same job as the write, so nothing can change it
    between the check and the send.
    """
    keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    base = {"module": session.request_id, "bus": bus, "did": "%04X" % did,
            "request": "2E%04X%s" % (did, data), "current": None}
    ended = _unlock_ended(session, expected_level)
    if ended:
        return {**base, **ended}
    if expected_current is not None:
        base["current"], status = _read_current(keeper, session, did, timeout_ms)
        if base["current"] != expected_current:
            what = ("the current value changed since the preview" if base["current"] is not None
                    else f"the current value could not be read again ({status})")
            return {**base, "sent": False, "status": "confirm_stale",
                    "reason": f"{what}; nothing was sent"}
    ensure_live(cancel)
    if authorize is not None:
        authorize()
    result = write_did(keeper, did, data, wait=read_wait(timeout_ms),
                       expect_header=session.response_id)
    return {**base, **result, "sent": result["status"] != "not_sent"}


def execute_routine(adapter, *, bus: str, module, rid: int, sub: int, data: str,
                    timeout_ms: int = 100, expected_level: int | None = None, cancel=None,
                    authorize: Callable[[], object] | None = None) -> dict:
    """Send a reviewed ``31`` routine control once (``authorize`` as above)."""
    keeper, session = _open(adapter, bus, module, timeout_ms, cancel)
    base = {"module": session.request_id, "bus": bus,
            "request": "31%02X%04X%s" % (sub, rid, data)}
    ended = _unlock_ended(session, expected_level)
    if ended:
        return {**base, **ended}
    if authorize is not None:
        authorize()
    result = routine_control(keeper, rid, sub=sub, data_hex=data, wait=read_wait(timeout_ms),
                             expect_header=session.response_id)
    return {**base, **result, "sent": result["status"] != "not_sent"}


__all__ = [
    "CONFIRM_TTL_S", "NOT_SAVED", "ConfirmationExpired", "OperationCancelled", "confirmation",
    "ensure_live", "preview_write_did", "preview_routine", "execute_write_did", "execute_routine",
]
