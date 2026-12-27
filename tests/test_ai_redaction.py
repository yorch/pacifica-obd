"""Egress redaction regressions (codex adversarial review, stage 2).

Each test here is a concrete leak the review demonstrated, so a regression fails
loudly rather than quietly shipping a key or the VIN to a remote model, a log or
the browser.

    uv run --extra web python tests/test_ai_redaction.py
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import random
import re

from pacifica_obd.web.ai import redact
from pacifica_obd.web.ai.keys import MASK, _RedactingFilter, set_logging_literals
from pacifica_obd.web.ai.providers import ProviderError, map_http_error

VIN = "1C2C7GBG9MR123456"
VIN_HEX = VIN.encode().hex().upper()
# An unusual-shaped key: it does not match any sk-/Bearer pattern, so only the
# literal value can catch it.
ODD_KEY = "customer-secret-12345"


def test_provider_error_body_never_becomes_the_message():
    """A 500 body quoting the credential and the VIN must not reach the client."""
    body = (f'{{"error":"upstream rejected credential {ODD_KEY}; '
            f'request VIN {VIN}"}}')
    for status in (400, 404, 429, 500, 503, 418, 422):
        err = map_http_error(status, body)
        assert ODD_KEY not in err.message, (status, err.message)
        assert VIN not in err.message, (status, err.message)
        assert "upstream rejected" not in err.message.lower()
    # …but the class of error is still useful
    assert map_http_error(429, body).code == "rate_limit"
    assert map_http_error(401, body).code == "auth"
    assert map_http_error(500, body).code == "unavailable"


def test_scrub_removes_literals_the_ascii_vin_and_the_hex_vin():
    text = f"key {ODD_KEY} vin {VIN} hex {VIN_HEX} raw-sk {MASK}"
    out = redact.scrub(text, keys=(ODD_KEY,), vin=VIN)
    assert ODD_KEY not in out
    assert VIN not in out
    assert VIN_HEX not in out, "the F190 hex encoding is a reversible VIN"
    assert VIN_HEX.lower() not in out
    # the redactor never depends on the caller knowing the VIN
    assert VIN not in redact.scrub(f"vin {VIN}")
    assert VIN_HEX not in redact.scrub(f"hex {VIN_HEX}")


def test_hex_redaction_does_not_eat_ordinary_hex():
    """Only a hex run that decodes to a VIN-shaped token may be replaced."""
    for innocent in ("010C", "62F190", "1234567890ABCDEF", "00" * 12):
        assert redact.scrub(innocent) == innocent


def test_stream_redactor_catches_a_vin_split_across_chunks():
    redactor = redact.StreamRedactor(lambda s: redact.scrub(s, vin=VIN))
    chunks = ["here it is: 1C2C7GBG9", "MR123456", " and some prose afterwards"]
    out = "".join(redactor.feed(c) for c in chunks) + redactor.flush()
    assert VIN not in out
    assert "some prose afterwards" in out, out
    # a key split the same way is caught too
    r2 = redact.StreamRedactor(lambda s: redact.scrub(s, keys=(ODD_KEY,)))
    out2 = "".join(r2.feed(c) for c in ["key=customer", "-secret-12345", " tail"]) + r2.flush()
    assert ODD_KEY not in out2


def test_logging_filter_masks_configured_literals_including_args_and_exc():
    set_logging_literals([ODD_KEY])
    filt = _RedactingFilter()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(filt)
    logger = logging.getLogger("pacifica_obd.test.redaction")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)

    logger.info("calling provider with %s", ODD_KEY)
    try:
        raise RuntimeError(f"upstream said {ODD_KEY} for {VIN}")
    except RuntimeError:
        logger.exception("request failed")
    text = stream.getvalue()
    assert ODD_KEY not in text, text
    assert VIN not in text, text


def test_chat_engine_scrubs_provider_and_internal_errors():
    """A provider error object carrying a secret must not reach the SSE stream."""
    from pacifica_obd.web.ai import chat as chat_mod
    from pacifica_obd.web.ai.config import AIConfig

    class LeakyProvider:
        id = "fake"
        label = "fake"

        async def stream(self, request):
            raise ProviderError("unavailable", f"upstream body: {ODD_KEY} / {VIN}")
            yield  # pragma: no cover - keeps this an async generator

    engine = chat_mod.ChatEngine(LeakyProvider(), config=AIConfig(provider="fake",
                                                                 model="fake-1"))
    engine._keys = (ODD_KEY,)          # as if configured in the key store

    async def drain():
        return [event async for event in engine.stream(messages=[])]

    events = asyncio.run(drain())
    blob = repr(events)
    assert ODD_KEY not in blob, blob
    assert VIN not in blob, blob
    assert any(e["event"] == "error" for e in events), events


def _encodings() -> dict[str, str]:
    """The VIN in every form it takes on its way from the bus to a screen."""
    pairs = [VIN_HEX[i:i + 2] for i in range(0, len(VIN_HEX), 2)]
    frames = ["7E8 10 14 62 F1 90 " + " ".join(pairs[:3]),
              "7E8 21 " + " ".join(pairs[3:10]), "7E8 22 " + " ".join(pairs[10:])]
    return {
        "lower case": VIN.lower(),
        "next to an underscore": f"vin_{VIN}_x",
        "glued to a label": f"VIN{VIN}",
        "after an escaped newline": r"x\n" + VIN + r"\n",
        "spaced hex": " ".join(pairs),
        "spaced lower-case hex": " ".join(pairs).lower(),
        "0x bytes": " ".join("0x" + pair for pair in pairs),
        "0x number": "0x" + VIN_HEX,
        "backslash-x": "".join("\\x" + pair for pair in pairs),
        "percent-encoded": "".join("%" + pair for pair in pairs),
        "colons": ":".join(pairs),
        "commas": ",".join(pairs),
        "after the response header": "62F190" + VIN_HEX,
        "ISO-TP frames": "\n".join(frames),
        "compact ISO-TP frames": "\n".join(frame.replace(" ", "") for frame in frames),
        "a JSON list of frames": json.dumps(frames),
        "a JSON list of frame objects": json.dumps([{"line": frame} for frame in frames]),
        "JSON inside JSON": json.dumps(json.dumps(frames)),
        "ELM multi-line form": "014\n0: 62 F1 90 " + " ".join(pairs[:3]) + "\n1: "
                               + " ".join(pairs[3:10]) + "\n2: " + " ".join(pairs[10:]),
        "29-bit frames": "\n".join("18 DA F1 10" + frame[3:] for frame in frames),
    }


def _shows_the_vin(text: str) -> bool:
    """True if eight characters of it in a row, or six as hex, are still readable."""
    plain = re.sub(r"<VIN:REDACTED[^>]*>", "|", text.upper())
    digits = re.sub(r"[^0-9A-F|]", "", plain)
    return any(VIN[i:i + 8] in plain for i in range(10)) or any(
        VIN_HEX[i:i + 12] in digits for i in range(0, len(VIN_HEX) - 10, 2))


def test_every_encoding_of_the_vin_is_redacted_at_once_and_streamed():
    for name, text in _encodings().items():
        assert not _shows_the_vin(redact.scrub(text)), name
        assert not _shows_the_vin(json.dumps(redact.scrub_obj({"a": [{"b": text}]}))), name
        # The worst case for a stream: one character at a time.
        stream = redact.StreamRedactor(redact.scrub)
        out = "".join(stream.feed(char) for char in text + " and more words after it")
        assert not _shows_the_vin(out + stream.flush()), f"streamed: {name}"
    # Frames kept as separate strings, and the bytes as numbers.
    frames = _encodings()["ISO-TP frames"].split("\n")
    assert not _shows_the_vin(json.dumps(redact.scrub_obj({"lines": frames})))
    assert str(ord(VIN[0])) not in json.dumps(redact.scrub_obj([ord(char) for char in VIN]))


def test_the_log_filter_covers_every_encoding():
    for name, text in _encodings().items():
        record = logging.LogRecord("x", logging.INFO, "f", 1, "read %s", (text,), None)
        _RedactingFilter().filter(record)
        assert not _shows_the_vin(record.getMessage()), name


def test_ordinary_text_is_left_alone():
    for text in ("010C", "1234567890ABCDEF", "00" * 12, "41 42 43", "12345678901234567",
                 "the internationalisation", "2026-12-27T10:11:12.123+00:00"):
        assert redact.scrub(text) == text


def test_a_known_vin_is_found_however_it_is_split():
    redact.register_vins([VIN])
    spaced = f"{VIN[:4]} {VIN[4:8]} {VIN[8:11]} {VIN[11:]}"
    assert VIN[11:] not in redact.scrub(spaced)
    tail = _encodings()["ISO-TP frames"].split("\n")[2]
    assert not _shows_the_vin(redact.scrub(tail)), "one frame shows the serial number"


def test_a_key_in_a_header_is_removed_whole():
    for text, secret in (("Authorization: Bearer abcdefgh12345678 x", "abcdefgh"),
                         ("{'x-api-key': 'zzz-odd-1'}", "zzz-odd"),
                         ('{\\"Authorization\\": \\"Bearer qwertyuiop\\"}', "qwerty"),
                         ("https://host/v1?key=abc123def&x=1", "abc123")):
        assert secret not in redact.scrub(text), text
        stream = redact.StreamRedactor(redact.scrub)
        out = "".join(stream.feed(char) for char in text + " and more words after it")
        assert secret not in out + stream.flush(), text


def test_long_evidence_is_shortened_by_whole_rows():
    rows = [{"code": f"P{number:04d}", "meaning": "x" * 60} for number in range(300)]
    text = redact.fit({"codes_total": 300, "codes": rows, "last": "kept"}, 4000)
    data = json.loads(text)
    assert len(text) <= 4000 and data["codes_total"] == 300 and data["last"] == "kept"
    assert data["codes_shown"] == f"{len(data['codes'])} of 300" and len(data["codes"]) > 20
    assert text.index("codes_shown") < text.index('"codes"')


def test_a_registered_vin_spelled_out_never_leaves_a_stream_in_part():
    redact.register_vins([VIN])
    forms = {"spaces": " ".join(VIN), "lines": "\n".join(VIN), "groups": f"{VIN[:2]} {VIN[2:]}",
             "decimals": ", ".join(str(ord(char)) for char in VIN)}
    for name, form in forms.items():
        text = "the car says " + form + " and that is all there is to say about it"
        whole = redact.scrub(text)
        assert form[:12] not in whole, name
        for seed in range(40):
            chunks, stream = random.Random(seed), redact.StreamRedactor(redact.scrub)
            at, out = 0, ""
            while at < len(text):
                size = chunks.randint(1, 9)
                out += stream.feed(text[at:at + size])
                at += size
            assert out + stream.flush() == whole, (name, seed)


def test_most_of_a_vin_is_redacted_like_a_whole_one():
    part = "1C4RC1BG7MR54321"          # 16 characters, as an older version stored it
    redact.register_vins([part, "", None, "NOTAVIN", "12345678"])
    assert part in redact.known_vins() and "12345678" not in redact.known_vins()
    for text in (part, f"b'{part}'", part.encode().hex(), " ".join(part)):
        assert "<VIN:redacted" in redact.scrub(text), text
        assert part[2:12] not in redact.scrub(text)


def test_a_vin_field_is_hidden_whatever_it_holds():
    from pacifica_obd.web.ai.backend import CacheToolBackend

    backend = CacheToolBackend()
    shown = backend._presentable({"rows": [{"vin": "b'ODD 1'", "vin_read": "XY-77"},
                                           {"vin": None, "code": "P0300"}]})
    assert "ODD" not in str(shown) and "XY-77" not in str(shown), shown
    assert shown["rows"][1] == {"vin": None, "code": "P0300"}
    again = backend._presentable(shown)
    assert again == shown, "a stand-in is not replaced by another one"


if __name__ == "__main__":
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            func()
            print(f"ok  {name}")
    print("all AI redaction checks passed")
