"""The pre-trip verdict: by module and severity, and never clean by omission.

    uv run python tests/test_core_verdict.py
"""
from __future__ import annotations

from pacifica_obd import pacifica_data
from pacifica_obd.verdict import (
    COMFORT_ECUS,
    SAFETY_ECUS,
    assess,
    is_misfire,
    modules_with_codes,
    safety_system,
    still_stands,
)

SAFETY = ("744", "747", "75A")
CLEAN_CODES = {"stored": [], "pending": [], "permanent": None, "total": 0,
               "read": {"stored": "ok", "pending": "ok", "permanent": "not_supported"}}
READINESS = {"available": True, "mil": False, "monitors": [{"name": "X", "complete": True}]}


def check(codes=None, *, generic=None, readiness=READINESS, status=None, modules=None, **parts):
    """A full clean check, with `codes` = {module: [(code, state)]} added."""
    names = modules or [*SAFETY, "7E0", "7BE"]
    parts.setdefault("discovery", {"modules": [{"request_id": m} for m in names]})
    parts.setdefault("dtcs", {"modules": [
        {"request_id": m, "status": (status or {}).get(m, "ok"),
         "dtcs": [{"code": c, "state": s} for c, s in (codes or {}).get(m, [])]}
        for m in names]})
    return assess(generic={**CLEAN_CODES, **(generic or {})}, readiness=readiness, **parts)


def test_only_a_full_clean_read_is_ready():
    result = check()
    assert (result["level"], result["reasons"], result["missing"]) == ("READY", [], []), result
    assert assess()["level"] == "INCOMPLETE", "nothing answered used to be READY"
    assert len(assess()["missing"]) == 4, assess()


def test_an_earlier_finding_stands_until_a_full_check_says_otherwise():
    clean, gap = check(), check(status={"747": "no_response"})
    assert not still_stands(clean, "DO_NOT_DRIVE", {"744"})
    assert still_stands(gap, "DO_NOT_DRIVE", {"744"}) and still_stands(gap, "ATTENTION", set())
    assert not still_stands(gap, "READY", set()) and not still_stands(gap, "INCOMPLETE", set())
    worse = check({"744": [("B0001", "active")]}, status={"747": "no_response"})
    assert not still_stands(worse, "DO_NOT_DRIVE", {"744"}), "this one says so itself"
    mute = {**clean, "unchecked": ["7BE"]}
    assert still_stands(mute, "ATTENTION", {"7BE"}) and not still_stands(mute, "ATTENTION", {"744"})
    assert modules_with_codes({"modules": [
        {"request_id": "744", "dtcs": [{"code": "B0001", "state": "history"}]},
        {"request_id": "747", "dtcs": [{"code": "C0001", "state": "not_tested"}]}]}) == {"744"}
    assert modules_with_codes(None) == set()


def test_a_scan_an_error_cut_short_is_not_called_stopped():
    scan = {"modules": [{"request_id": "7E0", "status": "ok", "dtcs": []}], "failed": True}
    result = check(discovery=scan, dtcs=scan)
    assert result["level"] == "INCOMPLETE", result
    assert "The search for control modules was not completed" in result["missing"], result
    assert any("(744) was not read" in line for line in result["missing"]), result
    assert "stopped" not in str(result) and "run to the end" not in str(result), result


def test_active_safety_faults_and_misfires_stop_the_trip():
    for module, code in (("744", "B0001"), ("747", "C0035"), ("747", "U0121"), ("75A", "C2200"),
                         ("7E0", "P0300"), ("7E0", "P0302")):
        result = check({module: [(code, "active")]})
        assert result["level"] == "DO_NOT_DRIVE" and code in result["reasons"][0], result


def test_other_codes_only_need_attention():
    # a speaker fault used to say DO NOT DRIVE because it is a body code
    for module, code, state in (("7BE", "B1A00", "active"), ("7E0", "P0171", "active"),
                                ("744", "B0001", "history"), ("747", "C0035", "stored"),
                                ("7E0", "P0300", "pending"), ("7E0", "P0300", "history")):
        result = check({module: [(code, state)]})
        assert result["level"] == "ATTENTION", (module, code, state, result)
    assert check({"744": [("B0001", "not_tested")]})["level"] == "READY"
    assert check(readiness={**READINESS, "mil": True})["level"] == "ATTENTION"


def test_generic_codes_are_judged_by_range():
    def stored(code, **kwargs):
        return check(generic={"stored": [{"code": code}]}, **kwargs)["level"]

    assert stored("P0301") == stored("C0035") == stored("B0001") == "DO_NOT_DRIVE"
    assert stored("P0171") == stored("B1A00") == stored("U0100") == "ATTENTION"
    # the engine controller itself says the misfire is not happening now
    assert stored("P0301", codes={"7E0": [("P0301", "stored")]}) == "ATTENTION"


def test_what_was_not_read_is_named():
    result = check(status={"747": "no_response"})
    assert result["level"] == "INCOMPLETE" and "747" in result["missing"][0], result
    result = check(modules=["744", "747", "7E0"])
    assert result["missing"] == ["The power steering controller (75A) did not answer"], result
    result = check(generic={"stored": None, "read": {"stored": "negative", "pending": "ok",
                                                     "permanent": "ok"}})
    assert result["level"] == "INCOMPLETE" and "stored engine codes" in result["missing"][0]
    assert check(readiness={"available": False})["level"] == "INCOMPLETE"
    cancelled = {"modules": [{"request_id": m} for m in SAFETY], "cancelled": True}
    assert check(discovery=cancelled)["level"] == "INCOMPLETE"
    found_more = {"modules": [{"request_id": m} for m in (*SAFETY, "7E0", "7BE", "753")]}
    assert "753" in check(discovery=found_more)["missing"][0]
    waiting = {**READINESS, "monitors": [{"name": "X", "complete": False}]}
    assert check(readiness=waiting)["level"] == "READY", "a waiting self-test is not a fault"


def test_missing_data_never_hides_a_fault():
    result = check({"744": [("B0001", "active")]}, status={"747": "no_response"}, readiness=None)
    assert result["level"] == "DO_NOT_DRIVE" and len(result["missing"]) == 2, result
    result = check({"7E0": [("P0171", "active")]}, status={"747": "no_response"})
    assert result["level"] == "ATTENTION" and result["missing"], result


def test_a_code_read_both_ways_is_listed_once():
    both = {"stored": [{"code": "P0300"}], "pending": [], "permanent": [],
            "read": {"stored": "ok", "pending": "ok", "permanent": "ok"}}
    result = check({"7E0": [("P0300", "active")]}, generic=both)
    assert result["level"] == "DO_NOT_DRIVE", result
    assert len([r for r in result["reasons"] if "P0300" in r]) == 1, result
    # A never-tested record is not a report, so the engine's own list still counts.
    assert check({"7E0": [("P0300", "not_tested")]}, generic=both)["reasons"], "code lost"


def test_a_known_module_decides_before_the_code_range():
    assert safety_system("C0035", "7BE") is None and safety_system("C0035") == "brake"
    assert safety_system("B1A00", "744") == "airbag" and safety_system(None) is None
    assert is_misfire("P0312") and not is_misfire("P0315") and not is_misfire("P030A")


def test_related_modules_do_not_stand_in_for_the_required_ones():  # SAFE-2, SAFE-4
    # occupant classification, ABS OBD and the brake booster answer; the real ones do not
    result = check(modules=["75E", "7E4", "7E3", "75A", "7E0"])
    assert result["level"] == "INCOMPLETE" and len(result["missing"]) == 2, result
    assert "744" in result["missing"][0] and "747" in result["missing"][1], result
    result = check(modules=[*SAFETY, "7BE"])
    assert result["missing"] == ["The engine computer (7E0) did not answer"], result


def test_the_cars_own_code_count_is_believed():  # SAFE-4
    result = check(readiness={**READINESS, "dtc_count": 2})
    assert result["level"] == "INCOMPLETE" and "reports 2 stored" in result["missing"][0], result
    stored = {"stored": [{"code": "P0171"}]}
    result = check(generic=stored, readiness={**READINESS, "dtc_count": 1})
    assert result["level"] == "ATTENTION" and not result["missing"], result


def test_a_partial_scan_is_not_a_full_check():  # SAFE-5
    found = {"modules": [{"request_id": m} for m in (*SAFETY, "7E0", "7BE")]}
    assert check(discovery={**found, "buses": ["can-c", "can-ihs"],
                            "range": ["700", "7FF"]})["level"] == "READY"
    result = check(discovery={**found, "buses": ["can-c"], "range": ["740", "7FF"]})
    assert result["level"] == "INCOMPLETE" and len(result["missing"]) == 2, result


def test_a_module_without_a_code_service_is_named_as_such():  # SAFE-10
    result = check(modules=[*SAFETY, "7E0", "753"], status={"753": "not_supported"})
    assert result["level"] == "INCOMPLETE", result
    assert "does not support reading trouble codes" in result["missing"][0], result


def with_reply(module, raw, *, status="not_supported", bus="can-ihs", **parts):
    names = [*SAFETY, "7E0", *([] if module in (*SAFETY, "7E0") else [module])]
    return check(modules=names, dtcs={"modules": [
        {"request_id": m, "dtcs": [], **({"status": status, "raw": raw, "bus": bus} if m == module
                                         else {"status": "ok"})} for m in names]}, **parts)


def test_comfort_equipment_without_a_code_service_is_named_but_no_gap():
    result = with_reply("7BF", "7F1911")
    assert (result["level"], result["missing"], result["unchecked"]) == ("READY", [], ["7BF"])
    assert "Not checked" in result["reasons"][0] and "7BF" in result["reasons"][0], result
    # Another gap or fault counts as before, and the note stays.
    result = with_reply("7BF", "7F1911", readiness=None)
    assert result["level"] == "INCOMPLETE" and "7BF" in result["reasons"][0], result
    result = with_reply("7BF", "7F1911", readiness={**READINESS, "mil": True})
    assert result["level"] == "ATTENTION" and "7BF" in result["reasons"][-1], result


def test_only_that_answer_from_a_known_comfort_module_is_let_off():
    for module in (*SAFETY, "7E0", "749", "7E2", "7E3", "7E4", "7E7", "75E", "753", "76B", "76E",
                   "742", "620", "7C8", "7FF"):
        result = with_reply(module, "7F1911")
        assert result["level"] == "INCOMPLETE" and not result["unchecked"], (module, result)
    for raw, status in (("7F1912", "not_supported"), (None, "not_supported"),
                        ("7F1011", "not_supported"), ("7F2211", "not_supported"),
                        ("7F1922", "negative"), ("7F197F", "negative"), (None, "no_response"),
                        (None, "not_read")):
        result = with_reply("7BF", raw, status=status)
        assert result["level"] == "INCOMPLETE" and result["missing"], (raw, status, result)
    for bus in ("can-c", None):
        assert with_reply("7BF", "7F1911", bus=bus)["level"] == "INCOMPLETE", bus


def test_every_comfort_module_is_in_the_dataset_and_none_is_a_safety_one():
    known = {row["ecu"] for row in pacifica_data.modules()}
    assert COMFORT_ECUS <= known, COMFORT_ECUS - known
    assert not COMFORT_ECUS & frozenset().union(*SAFETY_ECUS.values())


def test_a_partly_read_list_still_counts_its_codes():  # SAFE-3
    result = check(generic={"stored": [{"code": "P0301"}],
                            "read": {"stored": "no_response", "pending": "ok",
                                     "permanent": "ok"}})
    assert result["level"] == "DO_NOT_DRIVE" and "completely" in result["missing"][0], result


def test_the_engine_computer_has_a_plain_name():
    result = check({"7E0": [("P0171", "active")]})
    assert result["reasons"][0].endswith("in Engine computer (7E0)"), result


def test_every_verdict_says_what_to_do_next():
    def steps(*args, **parts):
        return " ".join(check(*args, **parts)["next_steps"])

    assert "towed" in steps({"744": [("B0001", "active")]})
    assert "airbags" in steps({"744": [("B0001", "active")]})
    assert "misfire" in steps({"7E0": [("P0300", "active")]})
    assert "checked soon, before" in steps({"7E0": [("P0171", "active")]})
    assert "checked soon, before" in steps(readiness={**READINESS, "mil": True})
    # Past and unconfirmed faults can wait, but not in a safety system.
    for state in ("history", "pending"):
        assert "usually wait" in steps({"7BE": [("U0100", state)]}), state
        assert "usually wait" not in steps({"747": [("C0035", state)]}), state
    assert "usually wait" not in steps({"7BE": [("U0100", "history")],
                                        "7E0": [("P0171", "stored")]})
    # A gap names the module, and says when another try is pointless.
    assert "(747) could not be read" in steps(status={"747": "no_response"})
    assert "(747) could not be read" in steps({"744": [("B0001", "active")]},
                                              status={"747": "no_response"})
    assert "(75A)" in steps(modules=["744", "747", "7E0"])
    unsupported = steps(modules=[*SAFETY, "7E0", "753"], status={"753": "not_supported"})
    assert "A workshop can" in unsupported and "check the car again" not in unsupported
    for silent in (steps(discovery={"modules": []}, dtcs={"modules": []}),
                   " ".join(assess()["next_steps"])):
        assert silent.startswith("Turn the ignition on"), silent
    everything = [steps(), *(steps({"7E0": [("P0300", state)]}) for state in
                             ("active", "stored", "pending", "history", "permanent"))]
    assert all(everything) and not any("safe to drive" in text for text in everything)


def test_a_stopped_check_does_not_blame_the_modules():
    stopped = {"modules": [], "cancelled": True}
    result = check(discovery=stopped, dtcs=stopped)
    assert result["level"] == "INCOMPLETE" and "stopped" in " ".join(result["missing"]), result
    assert "answer" not in " ".join(result["missing"]), result
    assert result["next_steps"] == ["Check the car again and let the check run to the end."]
    partly = {"modules": [{"request_id": "744", "status": "ok", "dtcs": []}], "cancelled": True}
    assert "did not answer" not in " ".join(check(discovery=partly, dtcs=partly)["missing"])


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all verdict checks passed")
