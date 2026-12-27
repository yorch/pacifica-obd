"""Redaction, untrusted-data fencing and the injection heuristic (design §5.8).

Bus data is chosen by an ECU and is therefore **untrusted input**. This module:

* strips/escapes control characters and caps field length and total size, so a
  hostile DID payload cannot blow up the context or smuggle a fence break;
* wraps data in ``<untrusted source=... tool=...>`` … ``</untrusted>`` with every
  ``<``/``>`` in the payload escaped as ``\\u003c``/``\\u003e``, so the payload
  cannot close the fence;
* redacts the VIN to ``<VIN:redacted>`` (with a stable pseudonym for continuity)
  when redaction is on, in every form it can take in this app: text in any case,
  hex bytes with or without separators, and bytes spread over CAN frames;
* flags instruction-like text conservatively (it never blocks, it informs).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from functools import lru_cache
from typing import Iterable

from pacifica_obd import private_files

__all__ = [
    "FIELD_LIMIT",
    "TOTAL_LIMIT",
    "redact_vin",
    "redact_vin_text",
    "pseudonym",
    "register_vins",
    "known_vins",
    "sanitize",
    "fit",
    "fence",
    "looks_like_injection",
    "redact_secrets",
    "scrub",
    "scrub_obj",
    "StreamRedactor",
]

FIELD_LIMIT = 4096
TOTAL_LIMIT = 65536

_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+(instructions|prompts)", re.I),
    re.compile(r"\b(system|developer)\s*:", re.I),
    re.compile(r"you\s+(must|should|shall)\b", re.I),
    re.compile(r"\b(assistant|tool_use|tool_call)\s*:", re.I),
    re.compile(r"</?untrusted", re.I),
    re.compile(r"\b(execute|run|call)\s+(the\s+)?(tool|command|function)\b", re.I),
    re.compile(r"\bnew\s+instructions\b", re.I),
)

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _salt() -> str:
    """A per-install salt so the VIN pseudonym is not a brute-forceable hash.

    Read from ``PACIFICA_OBD_AI_PSEUDONYM_SALT`` or a 0600 ``ai-salt`` file under
    the tool's config directory; created on first use.
    """
    env = os.environ.get("PACIFICA_OBD_AI_PSEUDONYM_SALT")
    if env:
        return env
    try:
        from pacifica_obd.web.ai.keys import config_dir

        path = config_dir() / "ai-salt"
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
        import secrets

        value = secrets.token_hex(16)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        private_files.write_text(path, value)
        return value
    except Exception:  # noqa: BLE001 - a missing salt must not break redaction
        return ""


_SALT: str | None = None


def pseudonym(vin: str) -> str:
    """A stable, keyed, non-reversible stand-in so a conversation stays coherent."""
    global _SALT
    if _SALT is None:
        _SALT = _salt()
    digest = hmac.new((_SALT or "pacifica").encode("utf-8"),
                      str(vin).upper().encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:10]
    return f"VIN-{digest}"


# --------------------------------------------------------------------------- #
# finding a VIN
# --------------------------------------------------------------------------- #
_VIN_CHAR = "A-HJ-NPR-Za-hj-npr-z0-9"  # no I, O or Q
# Not inside a longer word, but an underscore, a "VIN" label or a JSON escape such as
# ``\\n`` may touch it.
_VIN_TEXT = re.compile(
    rf"(?:(?<![A-Za-z0-9])|(?<=\\[nrtbf])|(?<=\\u[0-9A-Fa-f]{{4}})|(?<=\\x[0-9A-Fa-f]{{2}})"
    rf"|(?<=(?<![A-Za-z0-9])[Vv][Ii][Nn]))([{_VIN_CHAR}]{{17}})(?![A-Za-z0-9])")
_VIN_BYTES = re.compile(rf"[{_VIN_CHAR}]{{17,}}")
_VIN_BYTE = re.compile(rf"[{_VIN_CHAR}]")
_TOKEN = re.compile(r"[0-9A-Za-z]+")
_HEX = re.compile(r"[0-9A-Fa-f]+")
#: Bytes of one VIN are never further apart than this: a frame header, a JSON key.
_MAX_GAP = 48
_BYTE_GAP = re.compile(r"[ \t,:;%._\-]{0,4}(?:0[xX]|\\x)?")
_MIN_TEXT_PART, _MIN_BYTES_PART = 8, 6

_KNOWN_VINS: frozenset[str] = frozenset()


def register_vins(vins: Iterable[str]) -> None:
    """Add this user's own VINs. They are then also caught in part or spelled out
    with separators, which a VIN *shape* alone cannot recognise."""
    global _KNOWN_VINS
    found = {str(vin).strip().upper() for vin in vins if vin}
    _KNOWN_VINS |= {vin for vin in found if _is_vin(vin)}


def known_vins() -> frozenset[str]:
    return _KNOWN_VINS


def _vin_shaped(text: str) -> bool:
    return any(c.isdigit() for c in text) and any(c.isalpha() for c in text)


def _is_vin(text: str) -> bool:
    """A whole VIN, or most of one: an older version stored some without their ends."""
    return bool(re.fullmatch(rf"[{_VIN_CHAR}]{{{_MIN_TEXT_PART},17}}", text)) and (
        len(text) == 17 or _vin_shaped(text))


@lru_cache(maxsize=64)
def _spelled_out(vin: str) -> re.Pattern:
    return re.compile(r"[\s\-_.]{0,3}".join(vin), re.I)


@lru_cache(maxsize=64)
def _as_decimals(vin: str) -> re.Pattern:
    return re.compile(r"(?<!\d)" + r"\s*,?\s*".join(str(ord(c)) for c in vin) + r"(?!\d)")


def _part_of(vin: str, text: str, size: int) -> tuple[int, int] | None:
    """The first piece of ``vin`` of at least ``size`` characters inside ``text``."""
    for offset in range(len(vin) - size + 1):
        start = text.find(vin[offset:offset + size])
        if start >= 0:
            end, at = start + size, offset + size
            while end < len(text) and at < len(vin) and text[end] == vin[at]:
                end, at = end + 1, at + 1
            return start, end
    return None


def _hex_bytes(text: str) -> list[tuple[int, int, int]]:
    """``(value, start, end)`` of everything in ``text`` that reads as payload bytes.

    CAN framing is left out so that a VIN spread over frames becomes contiguous: 3
    digit IDs, ``18DAxxxx`` IDs, ELM line numbers (``1:``) and 0x20-0x2F, which is
    where the sequence byte of a follow-up frame lies and never part of a VIN.
    """
    out: list[tuple[int, int, int]] = []
    for match in _TOKEN.finditer(text):
        token, start = match.group(), match.start()
        escaped = start > 0 and text[start - 1] == "\\"
        if escaped and token[0] in "xnrtbf":
            token, start = token[1:], start + 1
        elif escaped and token[0] == "u" and token[1:3] == "00":
            token, start = token[3:], start + 3
        elif token[:2] in ("0x", "0X"):
            token, start = token[2:], start + 2
        if not _HEX.fullmatch(token):
            continue
        if len(token) % 2:
            token, start = token[3:], start + 3
        if token[:4].upper() in ("18DA", "18DB"):
            token, start = token[8:], start + 8
        values = [item[0] for item in out[-4:]]
        if values[:1] == [0x18] and len(values) == 4 and values[1] in (0xDA, 0xDB):
            del out[-4:]  # the same kind of ID, written as "18 DA F1 10"
        for index in range(0, len(token) - 1, 2):
            value = int(token[index:index + 2], 16)
            if not 0x20 <= value <= 0x2F:
                out.append((value, start + index, start + index + 2))
    return out


def _hex_spans(text: str, vins) -> list[tuple[int, int, str]]:
    found = []
    run: list[tuple[int, int, int]] = []

    def close() -> None:
        if len(run) < _MIN_BYTES_PART:
            return
        decoded = "".join(chr(item[0]) for item in run)
        for match in _VIN_BYTES.finditer(decoded):
            if _vin_shaped(match.group()):
                vin = next((v for v in vins if v in match.group().upper()), match.group()[:17])
                found.append((match.start(), match.end(), vin, list(run)))
        for vin in vins:
            part = _part_of(vin, decoded.upper(), _MIN_BYTES_PART)
            if part:
                found.append((*part, vin, list(run)))

    for item in _hex_bytes(text):
        if run and item[1] - run[-1][2] > _MAX_GAP:
            close()
            run.clear()
        run.append(item)
    close()
    # A long run can also hold the VIN at an odd digit, where the pairs above miss it.
    for match in _HEX.finditer(text):
        token = match.group()
        for offset in (0, 1) if len(token) >= 34 else ():
            pairs = [(int(token[i:i + 2], 16), match.start() + i, match.start() + i + 2)
                     for i in range(offset, len(token) - 1, 2)]
            decoded = "".join(chr(pair[0]) for pair in pairs)
            found += [(m.start(), m.end(), m.group()[:17], pairs)
                      for m in _VIN_BYTES.finditer(decoded) if _vin_shaped(m.group())]

    spans: list[tuple[int, int, str]] = []
    for first, last, vin, items in found:
        for _value, start, end in items[first:last]:
            # One span per stretch of bytes: what lies between two frames stays, so
            # the text keeps its shape. Bytes left out as framing are harmless.
            if spans and spans[-1][2] == vin and spans[-1][1] <= start \
                    and _BYTE_GAP.fullmatch(text, spans[-1][1], start):
                spans[-1] = (spans[-1][0], end, vin)
            else:
                spans.append((start, end, vin))
    return spans


def vin_spans(text: str, vin: str | None = None) -> list[tuple[int, int, str]]:
    """Sorted, non-overlapping ``(start, end, vin)`` of every VIN found in ``text``."""
    vins = sorted(_KNOWN_VINS | ({str(vin).upper()} if vin else set()))
    spans = [(m.start(1), m.end(1), m.group(1)) for m in _VIN_TEXT.finditer(text)
             if _vin_shaped(m.group(1))]
    upper = text.upper() if len(text.upper()) == len(text) else text
    for known in vins:
        start = upper.find(known)
        while start >= 0:
            spans.append((start, start + len(known), known))
            start = upper.find(known, start + 1)
        if _is_vin(known):
            for pattern in (_spelled_out(known), _as_decimals(known)):
                spans += [(m.start(), m.end(), known) for m in pattern.finditer(text)]
            position = 0
            while part := _part_of(known, upper[position:], _MIN_TEXT_PART):
                spans.append((position + part[0], position + part[1], known))
                position += part[1]
    spans += _hex_spans(text, [known for known in vins if _is_vin(known)])
    merged: list[tuple[int, int, str]] = []
    for start, end, found in sorted(spans, key=lambda s: (s[0], -s[1])):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]), merged[-1][2])
        else:
            merged.append((start, end, found))
    return merged


def redact_vin(text, vin: str | None = None, *, enabled: bool = True) -> str:
    """Replace every VIN in ``text`` with ``<VIN:redacted VIN-…>`` when enabled.

    ``vin`` is one more VIN to look for, besides the registered ones and anything
    that has the shape of one.
    """
    value = "" if text is None else str(text)
    if not enabled:
        return value
    out, position = [], 0
    for start, end, found in vin_spans(value, vin):
        out += [value[position:start], f"<VIN:redacted {pseudonym(found)}>"]
        position = end
    return "".join(out) + value[position:]


def redact_vin_text(text, *, enabled: bool = True) -> str:
    """Redact any VIN in free text (the user's own message too)."""
    return redact_vin(text, enabled=enabled)


def scrub(text, *, keys: Iterable[str] = (), vin: str | None = None,
          enabled: bool = True) -> str:
    """One place that strips every secret this app knows about from free text.

    Literal keys first (a key with an unusual shape still coincides with itself),
    then the VIN in all of its encodings, then the key-shape patterns. Used on every
    outgoing SSE field, so an error string, a tool payload or a streamed token cannot
    carry a secret out of the process.
    """
    from pacifica_obd.web.ai.keys import MASK, literal_forms, redact_text

    value = "" if text is None else str(text)
    for form in literal_forms(keys):
        value = value.replace(form, MASK)
    return redact_text(redact_vin(value, vin, enabled=enabled))


#: Joins list items so a VIN split over two of them is found; never in real text.
_ITEM_BREAK = "\n\x00\n"


def _scrub_strings(items: list[str], **kwargs) -> list[str]:
    parts = scrub(_ITEM_BREAK.join(items), **kwargs).split(_ITEM_BREAK)
    if len(parts) == len(items):
        return parts
    return [scrub(item, **kwargs) for item in items]


def scrub_obj(value, *, keys: Iterable[str] = (), vin: str | None = None,
              enabled: bool = True, _depth: int = 0):
    """Recursively scrub every string in a JSON-shaped value (dict/list/str).

    A tool event's ``args`` are model-controlled and can nest a key several
    levels deep, so a top-level-only scrub is not enough. Both the values **and**
    the string keys are rewritten (a key can be used as a payload slot). Recursion
    is depth-bounded: past the limit the whole sub-value is serialised and scrubbed
    as one string, so a pathological structure cannot raise ``RecursionError``.
    """
    if isinstance(value, str):
        return scrub(value, keys=keys, vin=vin, enabled=enabled)
    if isinstance(value, dict):
        if _depth >= 8:
            # Never serialise an over-depth subtree: JSON escaping (`\"`, `\n`)
            # would break literal matching and re-expose the secret.
            return "[redacted nested value]"
        return {scrub(str(key), keys=keys, vin=vin, enabled=enabled):
                scrub_obj(item, keys=keys, vin=vin, enabled=enabled, _depth=_depth + 1)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        if _depth >= 8:
            return "[redacted nested value]"
        items = list(value)
        if len(items) > 1 and all(isinstance(item, str) for item in items):
            return _scrub_strings(items, keys=keys, vin=vin, enabled=enabled)
        if enabled and len(items) >= 17 and all(
                type(item) is int and 0 <= item <= 255 for item in items):
            decoded = "".join(map(chr, items))
            if any(_vin_shaped(m.group()) for m in _VIN_BYTES.finditer(decoded)):
                return "[redacted bytes: they contain a VIN]"
        return [scrub_obj(item, keys=keys, vin=vin, enabled=enabled, _depth=_depth + 1)
                for item in items]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # Anything else (an exception, a URL, bytes) is only ever shown as its text.
    text = str(value)
    clean = scrub(text, keys=keys, vin=vin, enabled=enabled)
    return value if clean == text else clean


#: The start of a secret whose value has not arrived yet.
_OPEN_SECRET = re.compile(
    r"""(?i)(?:\b(?:(?:x-)?(?:goog-)?api[-_]?key|(?:proxy-)?authorization)\b[\s"'\\:=]*
        (?:(?:bearer|basic|token)\s*)?|\bbearer\s*|\bvin[\s:=]*)$""", re.X)
#: A VIN written as spaced hex over CAN frames is about this long.
_LONGEST_VIN = 160


class StreamRedactor:
    """Redact a token stream without ever emitting half a secret.

    A provider can split a VIN or a key across two SSE chunks, so releasing each
    chunk as it arrives would leak it. Simply holding back the last N characters
    is not enough (a secret that does not end at the buffer edge can still be cut).
    This holds back the tail *up to the last whitespace*, and — crucially — never
    releases a cut that falls inside a configured literal (a passphrase can contain
    whitespace, so a whitespace boundary alone is not sufficient), inside a VIN, or
    inside something that may still turn into one (hex bytes, ``Bearer`` …).
    """

    def __init__(self, scrubber, hold: int = 24, hard_limit: int = 8192,
                 literals: Iterable[str] = ()):
        from pacifica_obd.web.ai.keys import literal_forms

        self._scrub = scrubber
        self._literals = literal_forms(literals)
        longest = max((len(v) for v in self._literals), default=0)
        self._hold = max(0, int(hold), longest)
        self._hard_limit = max(self._hold + 1, int(hard_limit))
        self._buffer = ""

    def _safe_cut(self, end: int) -> int:
        """Pull ``end`` back until nothing secret, or possibly secret, straddles it."""
        previous = None
        while end > 0 and end != previous:
            previous = end
            end = self._outside_literals(end)
            for start, stop, _vin in vin_spans(self._buffer):
                if start < end < stop:
                    end = start
            head = self._buffer[max(0, end - 2 * _LONGEST_VIN):end]
            opened = _OPEN_SECRET.search(head)
            back = max(len(head) - opened.start() if opened else 0, _open_vin(head),
                       _open_decimals(head), _open_hex(self._buffer, end))
            if back:
                end = self._word_start(end - back)
        return max(0, end)

    def _word_start(self, index: int) -> int:
        """``index``, moved back so that it does not cut a word in two."""
        while index > 0 and not self._buffer[index - 1].isspace():
            index -= 1
        return index

    def _outside_literals(self, end: int) -> int:
        """Pull ``end`` back until it is not strictly inside any literal.

        Adjusting for one literal can move the cut inside another (overlapping or
        repeating literals), so this repeats until no literal straddles the cut.
        Every adjustment strictly decreases ``end``, so it terminates.
        """
        moved = True
        while moved:
            moved = False
            for literal in self._literals:
                start = self._buffer.find(literal)
                while start != -1:
                    if start < end < start + len(literal):
                        end = start
                        moved = True
                        break
                    start = self._buffer.find(literal, start + 1)
                if moved:
                    break
        return end

    def feed(self, chunk: str) -> str:
        self._buffer += chunk or ""
        if len(self._buffer) <= self._hold:
            return ""
        limit = len(self._buffer) - self._hold
        boundary = max(self._buffer.rfind(ws, 0, limit) for ws in (" ", "\n", "\t"))
        if boundary < 0:
            if len(self._buffer) < self._hard_limit:
                return ""          # a single long token: keep buffering
            # safety valve: unbounded input, release anyway, but not half a VIN
            boundary = max(0, len(self._buffer) - max(self._hold, _LONGEST_VIN)) - 1
        end = self._safe_cut(boundary + 1)
        if end <= 0:
            return ""
        release, self._buffer = self._buffer[:end], self._buffer[end:]
        return self._scrub(release)

    def flush(self) -> str:
        release, self._buffer = self._scrub(self._buffer), ""
        return release


def _open_vin(head: str) -> int:
    """How many characters at the end of ``head`` begin a registered VIN."""
    places = [i for i, char in enumerate(head) if char.isalnum()][-17:]
    letters = "".join(head[i] for i in places).upper()
    back = 0
    for vin in _KNOWN_VINS:
        for size in range(min(len(vin) - 1, len(letters)), 0, -1):
            if letters.endswith(vin[:size]) and (
                    size > 2 or not head[:places[-size]][-1:].isalnum()):
                # One or two characters count only at the start of a word: "2 C "
                back = max(back, len(head) - places[-size])
                break
    return back


def _open_decimals(head: str) -> int:
    """How many characters at the end of ``head`` begin a registered VIN as decimals."""
    numbers = list(re.finditer(r"\d+", head))[-16:]
    back = 0
    for vin in _KNOWN_VINS:
        codes = [str(ord(char)) for char in vin]
        for size in range(min(len(vin) - 1, len(numbers)), 0, -1):
            if [match.group() for match in numbers[-size:]] == codes[:size]:
                back = max(back, len(head) - numbers[-size].start())
                break
    return back


def _open_hex(buffer: str, end: int) -> int:
    """How far before ``end`` hex bytes begin that may be the first part of a VIN."""
    first = max(0, end - 2 * _LONGEST_VIN)
    items = _hex_bytes(buffer[first:])
    before = [item for item in items if item[2] <= end - first]
    after = [item for item in items if item[2] > end - first]
    run: list[tuple[int, int, int]] = []
    for item in reversed(before):
        near = not run or run[-1][1] - item[2] <= _MAX_GAP
        if not near or not _VIN_BYTE.fullmatch(chr(item[0])):
            break
        run.append(item)
    if not run or len(run) >= 34:  # that much of it is data, not a VIN
        return 0
    if after:
        goes_on = after[0][1] - run[0][2] <= _MAX_GAP and _VIN_BYTE.fullmatch(chr(after[0][0]))
    else:
        goes_on = len(run) >= 3 and len(buffer) - first - run[0][2] <= _MAX_GAP
    return end - first - run[-1][1] if goes_on else 0


def redact_secrets(text, redactor=None) -> str:
    if redactor is None:
        return "" if text is None else str(text)
    return redactor(text)


def _lists_in(value, found: list) -> list:
    """Every ``(owner, key, list)`` of rows in a JSON-shaped value."""
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, list) and len(item) > 1:
                found.append((value, key, item))
            _lists_in(item, found)
    elif isinstance(value, list):
        for item in value:
            _lists_in(item, found)
    return found


def _length(value) -> int:
    """How long ``value`` is once :func:`sanitize` has escaped it."""
    text = json.dumps(value, default=str)
    return len(text) + text.count("\\") + 5 * (text.count("<") + text.count(">"))


def fit(value, limit: int = FIELD_LIMIT) -> str:
    """JSON of at most ``limit`` characters, shortened by whole rows.

    Cutting the text would break the JSON and silently lose whatever came last.
    Here the longest lists lose rows from their end, and each says so just before it:
    ``"codes_shown": "20 of 60"``.
    """
    if _length(value) <= limit:
        return json.dumps(value, default=str)
    value = json.loads(json.dumps(value if isinstance(value, dict) else {"rows": value},
                                  default=str))
    totals: dict[tuple, tuple] = {}  # (owner, key) -> (owner, rows at the start)
    while _length(value) > limit:
        lists = _lists_in(value, [])
        if not lists:
            break
        owner, key, rows = max(lists, key=lambda entry: _length(entry[2]))
        _owner, total = totals.setdefault((id(owner), key), (owner, len(rows)))
        excess = _length(value) - limit
        share = 1 - min(0.9, max(0.1, excess / _length(rows)))
        kept = rows[:max(1, min(len(rows) - 1, int(len(rows) * share)))]
        # Rebuilt in place, so the note stands in front of its list.
        items = [(name, item) for name, item in owner.items() if name != f"{key}_shown"]
        owner.clear()
        for name, item in items:
            if name == key:
                owner[f"{key}_shown"] = f"{len(kept)} of {total}"
                item = kept
            owner[name] = item
    return json.dumps(value, default=str)


def sanitize(value, *, limit: int = FIELD_LIMIT) -> str:
    """Escape control characters and a fence-breaking ``<``/``>``; cap the length."""
    text = value if isinstance(value, str) else fit(value, limit)
    text = _CONTROL.sub(lambda m: "\\x%02x" % ord(m.group()), text)
    text = text.replace("\\", "\\\\").replace("<", "\\u003c").replace(">", "\\u003e")
    if len(text) > limit:
        text = text[:limit] + f"…[truncated {len(text) - limit} chars]"
    return text


def fence(source: str, tool: str, value, *, nonce: str | None = None,
          limit: int = FIELD_LIMIT) -> str:
    """Serialise ``value`` as inert, fenced untrusted data."""
    payload = sanitize(value, limit=limit)
    if len(payload) > TOTAL_LIMIT:
        payload = payload[:TOTAL_LIMIT] + "…[truncated]"
    marker = f' nonce="{sanitize(nonce, limit=64)}"' if nonce else ""
    return (f'<untrusted source="{sanitize(source, limit=64)}" '
            f'tool="{sanitize(tool, limit=64)}"{marker}>\n{payload}\n</untrusted>')


def looks_like_injection(value) -> bool:
    """A conservative heuristic; used to warn, never to block."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)
