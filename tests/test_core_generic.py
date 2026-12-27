"""Generic OBD-II reads through real python-OBD and pyserial against a fake adapter.

    uv run python tests/test_core_generic.py
"""
from __future__ import annotations

from contextlib import contextmanager

from fake_elm import FAKE_VIN, FakeCar, FakeElm, serve_pty
from pacifica_obd import obd_generic as g
from pacifica_obd.adapter import AdapterError


@contextmanager
def connected(car=None, **car_options):
    elm = FakeElm(car=car if car is not None else FakeCar(**car_options))
    port, stop = serve_pty(elm)
    conn = None
    try:
        conn = g.open_connection(port, timeout=0.5)
        elm.sent.clear()
        yield conn, elm
    finally:
        if conn is not None:
            conn.close()
        stop()


def test_codes_are_read_from_all_three_modes():
    codes = {"stored": ["P0171", "C0035"], "pending": ["P0300"], "permanent": ["P0171"]}
    with connected(**codes) as (conn, elm):
        codes = g.read_codes(conn)
        assert [d["code"] for d in codes["stored"]] == ["P0171", "C0035"], codes
        assert [d["code"] for d in codes["pending"]] == ["P0300"]
        assert [d["code"] for d in codes["permanent"]] == ["P0171"], "mode 0A was never sent"
        assert codes["read"] == {"stored": "ok", "pending": "ok", "permanent": "ok"}
        assert codes["total"] == 3, "the same code in two lists is one code"
        assert all(d["description"] for d in codes["stored"]), codes
        assert not any(c.replace(" ", "").startswith("ATSP") for c in elm.sent)


def test_a_failed_read_is_never_an_empty_list():
    refused = FakeCar(obd={"03": "7F0322", "07": None, "0A": "7F0A11"})
    with connected(refused) as (conn, _elm):
        codes = g.read_codes(conn)
        assert codes["stored"] is None and codes["read"]["stored"] == "negative", codes
        assert codes["pending"] is None and codes["read"]["pending"] == "no_response"
        assert codes["permanent"] is None and codes["read"]["permanent"] == "not_supported"
        assert codes["total"] is None
    with connected(permanent=None) as (conn, _elm):
        codes = g.read_codes(conn)
        assert codes["stored"] == [] and codes["read"]["stored"] == "ok" and codes["total"] == 0
        assert codes["read"]["permanent"] == "not_supported", codes


def test_no_car_is_an_error_not_a_clean_result():
    with connected(FakeCar(obd={k: None for k in FakeCar().obd})) as (conn, _elm):
        assert g.link_state(conn) == "adapter", conn.status()
        for read in (g.read_codes, g.read_readiness, g.read_freeze, g.clear_codes):
            try:
                read(conn)
            except g.VehicleNotAnswering as exc:
                assert "ignition" in str(exc)
            else:
                raise AssertionError(f"{read.__name__} returned without a car")
        assert g.connection_info(conn)["voltage"], "ATRV needs no car"
    try:
        g.open_connection("/dev/null")
    except AdapterError:
        pass
    else:
        raise AssertionError("a port with no adapter was accepted")


def test_the_vin_keeps_its_first_and_last_characters():
    with connected() as (conn, _elm):
        assert g.read_vin(conn) == FAKE_VIN
    with connected(vin=None) as (conn, _elm):
        assert g.read_vin(conn) is None


def test_freeze_frame_values_are_read():
    with connected(stored=["P0171"]) as (conn, elm):
        frame = g.read_freeze(conn)
        assert frame["dtc"] == "P0171" and frame["status"] == "ok", frame
        values = {p["name"]: p["value"] for p in frame["params"]}
        assert values == {"Engine RPM": 1726.0, "Coolant temp": 83}, frame
        # python-OBD repeats its last command with a bare CR: mixing in a direct
        # interface call would have made this re-send the freeze request.
        assert [d["code"] for d in g.read_codes(conn)["stored"]] == ["P0171"], elm.sent
    with connected() as (conn, _elm):
        frame = g.read_freeze(conn)
        assert frame["dtc"] is None and frame["status"] == "ok", frame


def test_clear_is_sent_once_and_only_success_when_the_car_says_so():
    with connected() as (conn, elm):
        result = g.clear_codes(conn)
        assert result["cleared"] is True and result["after"]["total"] == 0, result
        assert elm.sent.count("04") == 1, elm.sent
    for reply, status in (("7F0433", "negative"), (None, "no_response")):
        with connected(FakeCar(stored=["P0171"], obd={"04": reply})) as (conn, elm):
            result = g.clear_codes(conn)
            assert result["cleared"] is False and result["status"] == status, result
            assert result["reason"] and result["after"] is None
            assert elm.sent.count("04") == 1, ("a clear must never be retried", elm.sent)


def test_readiness_and_live_values():
    with connected(mil=True, stored=["P0171"]) as (conn, _elm):
        ready = g.read_readiness(conn)
        assert ready["available"] and ready["mil"] and not ready["ready"], ready
        assert ready["monitors"] and ready["dtc_count"] == 1
        commands, rejected = g.select_live(["rpm", "ELM_VOLTAGE", "CLEAR_DTC", "NOPE", "GET_DTC"])
        assert rejected == ["CLEAR_DTC", "NOPE", "GET_DTC"], rejected
        rows = {row["name"]: row for row in g.read_live(conn, commands)}
        assert rows["RPM"]["value"]["value"] == 1726.0, rows
        assert g.value_text(rows["ELM_VOLTAGE"]["value"]) == "12.4 volt", rows
    with connected(FakeCar(obd={"0101": "7F0122"})) as (conn, _elm):
        ready = g.read_readiness(conn)
        assert ready["available"] is False and ready["status"] == "negative", ready


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all generic OBD checks passed")
