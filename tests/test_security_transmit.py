"""The key is authorised at the moment of transmit, not seconds earlier.

Codex (adversarial review) showed a window: ``consume`` returns a positive
decision, the caller then configures the bus and opens a diagnostic session, and
during those seconds the lease can expire or be superseded — yet the key still
went out. ``SecurityLeaseStore.authorize`` closes that window, and
``diag_session.confirm_unlock`` calls it immediately before the write. These tests
pin both halves.

    uv run python tests/test_security_transmit.py
"""
from __future__ import annotations

from pacifica_obd import security as policy
from pacifica_obd.diag_session import SessionKeeper, confirm_unlock, prepare_unlock
from pacifica_obd.web.bus import FakeAdapter

MODULE, LEVEL, BUS, GEN = "7E0", 1, "can-c", "gen-1"


class Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _consumed(store, *, ttl_s: float = 30.0):
    """Issue a seed and consume its lease, as the confirm step does."""
    lease = store.issue(MODULE, LEVEL, "A1B2C3D4", bus=BUS, generation=GEN,
                        key_hex="E0E2DC58", ttl_s=ttl_s)
    decision = store.consume(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                             generation=GEN)
    assert decision.send, decision
    return lease


def test_authorize_accepts_a_freshly_consumed_lease():
    store = policy.SecurityLeaseStore(clock=Clock())
    lease = _consumed(store)
    decision = store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                               generation=GEN)
    assert decision.send is True, decision
    assert decision.status == "ok"


def test_authorize_refuses_after_the_ttl_elapses_between_consume_and_transmit():
    clock = Clock()
    store = policy.SecurityLeaseStore(clock=clock)
    lease = _consumed(store, ttl_s=30.0)
    clock.now += 31.0  # opening the session outlived the lease
    decision = store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                               generation=GEN)
    assert decision.send is False
    assert decision.status == "expired", decision


def test_authorize_refuses_a_lease_superseded_by_a_newer_seed_request():
    store = policy.SecurityLeaseStore(clock=Clock())
    lease = _consumed(store)
    store.invalidate(MODULE, LEVEL, BUS)  # someone asked for a new seed
    decision = store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                               generation=GEN)
    assert decision.send is False
    assert decision.status == "superseded", decision


def test_authorize_refuses_a_changed_adapter_generation():
    store = policy.SecurityLeaseStore(clock=Clock())
    lease = _consumed(store)
    decision = store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                               generation="gen-2")
    assert decision.send is False
    assert decision.status == "generation_mismatch", decision


def test_authorize_refuses_a_different_target():
    store = policy.SecurityLeaseStore(clock=Clock())
    lease = _consumed(store)
    decision = store.authorize(lease.token, module="744", level=LEVEL, bus=BUS,
                               generation=GEN)
    assert decision.send is False
    assert decision.status == "mismatch", decision


def test_authorize_refuses_a_lease_that_was_never_confirmed():
    store = policy.SecurityLeaseStore(clock=Clock())
    lease = store.issue(MODULE, LEVEL, "A1B2C3D4", bus=BUS, generation=GEN)
    decision = store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                               generation=GEN)
    assert decision.send is False
    assert decision.status == "not_consumed", decision


def test_authorize_is_single_use():
    store = policy.SecurityLeaseStore(clock=Clock())
    lease = _consumed(store)
    assert store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                           generation=GEN).send is True
    again = store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                            generation=GEN)
    assert again.send is False
    assert again.status == "consumed", again


def _prepared(clock):
    """A previewed key on a scripted module, with everything on one clock."""
    adapter = FakeAdapter(modules={"744": 0x4C4})
    keeper = SessionKeeper(adapter, clock=clock)
    leases = policy.SecurityLeaseStore(ttl_s=60.0, clock=clock)
    target = {"bus": BUS, "module": "744", "level": LEVEL, "generation": GEN}
    preview = prepare_unlock(keeper, leases, **target, timeout_ms=10,
                             provider=lambda seed, **_context: 0x11223344)
    assert preview["status"] == "preview" and adapter.keys_sent == [], preview
    return adapter, keeper, leases, preview["token"], target


def test_confirm_authorizes_after_the_session_is_checked_and_before_the_key():
    """A lease that lapses while the module is addressed must still stop the key."""
    clock = Clock()
    adapter, keeper, leases, token, target = _prepared(clock)
    consume = leases.consume

    def consume_then_lapse(*args, **kwargs):
        decision = consume(*args, **kwargs)
        clock.now += 61.0
        return decision

    leases.consume = consume_then_lapse
    result = confirm_unlock(keeper, leases, token, **target, timeout_ms=10)
    assert result["status"] == "expired" and result["sent"] is False, result
    assert adapter.keys_sent == []


def test_confirm_transmits_exactly_once_after_a_positive_authorisation():
    adapter, keeper, leases, token, target = _prepared(Clock())
    result = confirm_unlock(keeper, leases, token, **target, timeout_ms=10)
    assert result["sent"] is True and result["request"] == "270211223344", result
    again = confirm_unlock(keeper, leases, token, **target, timeout_ms=10)
    assert again["status"] == "consumed" and again["sent"] is False, again
    assert len(adapter.keys_sent) == 1


def test_reserve_stops_an_older_seed_inheriting_the_newest_epoch():
    """The race: preview A reads seed A, another read bumps, A then issues.

    Issuing used to bump the epoch itself, so the stale seed A got the newest epoch
    and passed both consume() and authorize(). Reserving *before* the read stamps
    the lease with the epoch of its own read instead.
    """
    store = policy.SecurityLeaseStore(clock=Clock())
    # preview A reserves, then reads seed A
    epoch_a = store.reserve(MODULE, LEVEL, BUS)
    lease_a = store.issue(MODULE, LEVEL, "A1B2C3D4", bus=BUS, generation=GEN,
                          key_hex="E0E2DC58", epoch=epoch_a, created=1000.0)
    # another seed request for the same target arrives and completes
    store.reserve(MODULE, LEVEL, BUS)
    # A's lease is now superseded, even though it was issued after that read began
    decision = store.consume(lease_a.token, module=MODULE, level=LEVEL, bus=BUS,
                             generation=GEN)
    assert decision.send is False
    assert decision.status == "superseded", decision


def test_the_ttl_starts_when_the_seed_was_acquired():
    """A slow multi-frame read must not extend the lease by the read's duration."""
    clock = Clock()
    store = policy.SecurityLeaseStore(clock=clock)
    epoch = store.reserve(MODULE, LEVEL, BUS)
    lease = store.issue(MODULE, LEVEL, "A1B2C3D4", bus=BUS, generation=GEN,
                        epoch=epoch, created=960.0)   # acquired 40 s ago
    assert lease.expired(clock.now) is True
    decision = store.authorize(lease.token, module=MODULE, level=LEVEL, bus=BUS,
                               generation=GEN)
    assert decision.send is False and decision.status == "expired", decision


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all pre-transmit authorisation checks passed")
