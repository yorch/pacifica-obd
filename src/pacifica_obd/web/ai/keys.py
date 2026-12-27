"""Key storage, redaction and egress review (design §5.4).

Rules this module exists to enforce:

* keys live in ``$PACIFICA_OBD_HOME/ai.json`` (else ``$XDG_CONFIG_HOME`` /
  ``~/.config``), created **0600** with a 0700 parent; a looser file is refused
  rather than silently used;
* environment variables win over the file, for CI and one-off runs;
* a key is **never** logged, returned by the API, put in a report or written to
  the diagnostic store. A logging filter rewrites anything that looks like a key
  before it reaches a handler;
* a key is **bound to one endpoint**: the address it was saved for. Everything that
  sends a key gets it from :meth:`KeyStore.key_for`, which returns nothing for any
  other address, so changing the base URL never hands over an existing key.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

from pacifica_obd.web.ai import presets as _presets

__all__ = [
    "KeyStoreError",
    "KeyStore",
    "config_dir",
    "config_path",
    "read_json_file",
    "write_json_file",
    "redact_text",
    "literal_forms",
    "same_endpoint",
    "key_endpoints",
    "install_logging_filter",
    "set_logging_literals",
    "MASK",
]

MASK = "sk-…redacted"

_KEY_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    # `x-api-key: v`, `{'x-api-key': 'v'}`, `{\"Authorization\": \"Bearer v\"}`: the name
    # and value may be quoted (even escaped), and a scheme word may come first.
    re.compile(r"""(?i)\b(?:(?:x-)?(?:goog-)?api[-_]?key|(?:proxy-)?authorization)\b
                   (?:\\*["'])?\s*[:=]\s*(?:\\*["'])?
                   (?:(?:bearer|basic|token)\s+)?
                   (?:[^\s"',;\\]|\\(?!["']))+""", re.X),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{8,}"),
    re.compile(r"(?i)(?<=[?&])(?:key|token|access_token)=[^&\s\"'#]+"),
)

_ENV_KEYS: dict[str, tuple[str, ...]] = {
    pid: _presets.preset_key_env(pid) for pid in _presets.PRESETS
}
#: A couple of historical aliases kept working (the pre-preset ids).
_ENV_KEYS.setdefault("openai_compat",
                     ("PACIFICA_OBD_AI_KEY_OPENAI_COMPAT", "PACIFICA_OBD_AI_KEY_OPENAI"))
for _alias, _target in (("openai_compat", "PACIFICA_OBD_AI_KEY_OPENAI"),
                        ("anthropic", "ANTHROPIC_API_KEY"),
                        ("openai", "OPENAI_API_KEY"),
                        ("gemini", "GEMINI_API_KEY")):
    _names = list(_ENV_KEYS.get(_alias, ()))
    if _target not in _names:
        _names.append(_target)
    _ENV_KEYS[_alias] = tuple(_names)
del _alias, _target, _names


class KeyStoreError(RuntimeError):
    """The key file is missing, insecure, or malformed."""


# --------------------------------------------------------------------------- #
# paths + file IO
# --------------------------------------------------------------------------- #
def config_dir() -> Path:
    home = os.environ.get("PACIFICA_OBD_HOME")
    if home:
        return Path(home).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "pacifica-obd"
    return Path.home() / ".config" / "pacifica-obd"


def config_path() -> Path:
    return config_dir() / "ai.json"


def _check_permissions(path: Path) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if mode & 0o077:
        raise KeyStoreError(
            f"{path} is readable by other users (mode {mode:03o}); run `chmod 600 {path}`"
        )


def read_json_file(path: Path | None = None) -> dict:
    """Read the config JSON, enforcing 0600. Missing file → ``{}``."""
    path = Path(path) if path else config_path()
    if not path.exists():
        return {}
    _check_permissions(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError) as exc:
        raise KeyStoreError(f"could not read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise KeyStoreError(f"{path} does not contain a JSON object")
    return data


def write_json_file(data: dict, path: Path | None = None) -> Path:
    """Atomically write the config JSON with mode 0600 (parent 0700)."""
    path = Path(path) if path else config_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=".ai-", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            try:
                os.unlink(temp)
            except OSError:
                pass
    return path


# --------------------------------------------------------------------------- #
# which endpoint a key belongs to
# --------------------------------------------------------------------------- #
def _endpoint(url: str | None) -> tuple:
    """Comparable parts of a URL; ``()`` when there is no usable one."""
    try:
        parts = urlsplit(str(url or "").strip())
        port = parts.port
    except ValueError:
        return ()
    if not parts.hostname:
        return ()
    scheme = parts.scheme.lower()
    return (scheme, parts.hostname.lower(), port or {"https": 443, "http": 80}.get(scheme),
            parts.path.rstrip("/"), parts.query)


def same_endpoint(first: str | None, second: str | None) -> bool:
    """True for two spellings of one endpoint. A different path is a different one:
    a gateway can route each path to another party."""
    return bool(_endpoint(first)) and _endpoint(first) == _endpoint(second)


def key_endpoints(raw: dict) -> dict[str, str]:
    """``{provider: endpoint}`` for every key in a config file.

    A file from before endpoints were recorded gets the address its key was used
    with: the saved base URL of the selected provider, else the preset's own.
    ``""`` means the key was saved before any address was known.
    """
    recorded = raw.get("key_endpoints")
    recorded = recorded if isinstance(recorded, dict) else {}
    out = {}
    for provider in raw.get("keys") or {}:
        if isinstance(recorded.get(provider), str):
            out[provider] = recorded[provider]
        else:
            saved = raw.get("base_url") if raw.get("provider") == provider else None
            out[provider] = str(saved or _presets.default_base_url(provider) or "")
    return out


# --------------------------------------------------------------------------- #
# redaction
# --------------------------------------------------------------------------- #
def literal_forms(keys) -> tuple[str, ...]:
    """Each secret as typed, JSON-escaped and percent-encoded; longest first.

    Very short values are left out: masking them would shred ordinary text.
    """
    forms = set()
    for key in keys:
        text = str(key or "")
        if len(text) >= 6:
            forms |= {text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1],
                      quote(text, safe="")}
    return tuple(sorted(forms, key=len, reverse=True))


def redact_text(text, extra_keys=()) -> str:
    """Mask key-shaped material in ``text``; the configured literals always win."""
    if text is None:
        return ""
    out = str(text)
    for form in literal_forms(extra_keys):
        out = out.replace(form, MASK)
    for pattern in _KEY_PATTERNS:
        out = pattern.sub(MASK, out)
    return out


_LITERALS: tuple[str, ...] = ()


def set_logging_literals(values, *, merge: bool = True) -> None:
    """Register configured key values so the log filter masks them too.

    A key with an unusual shape (a passphrase, a proxy token) does not match the
    key-shape patterns, so only the literal value can catch it. Values are merged
    with whatever was registered before so a **retired** key (rotated or deleted
    while a request is still in flight) stays masked.
    """
    global _LITERALS
    incoming = {str(v) for v in values if v}
    if merge:
        incoming |= set(_LITERALS)
    _LITERALS = tuple(sorted(incoming, key=len, reverse=True))


def _scrub(value: str) -> str:
    """Mask key literals *and* VIN-shaped text (including its hex form) in logs."""
    try:
        from pacifica_obd.web.ai import redact

        return redact.scrub(value, keys=_LITERALS)
    except Exception:  # noqa: BLE001 - logging must never raise
        return redact_text(value, _LITERALS)


def _scrub_obj(value):
    """Recursively mask every string (and dict key) in a log payload."""
    try:
        from pacifica_obd.web.ai import redact

        return redact.scrub_obj(value, keys=_LITERALS)
    except Exception:  # noqa: BLE001 - logging must never raise
        return value


class _RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = _scrub(record.msg)
            else:  # a structure, or an exception logged as the message itself
                record.msg = _scrub_obj(record.msg)
            if record.args:
                # Dict/list args nest, so scratch the whole structure, not just
                # the top-level strings (a credential one level down would leak).
                # A positional tuple must stay a tuple: logging formats it by
                # position and a list breaks `%`-formatting.
                if isinstance(record.args, tuple):
                    record.args = tuple(_scrub_obj(a) for a in record.args)
                else:
                    record.args = _scrub_obj(record.args)
            # An exception's text is formatted separately from msg/args: the
            # traceback comes from exc_info, which no formatter scrubs. Format it
            # here, scrub it, and hand the clean text on (exc_text wins over
            # exc_info in logging.Formatter).
            if record.exc_info:
                record.exc_text = _scrub(
                    logging.Formatter().formatException(record.exc_info))
                record.exc_info = None
            elif isinstance(record.exc_text, str):
                record.exc_text = _scrub(record.exc_text)
            if isinstance(record.stack_info, str):
                record.stack_info = _scrub(record.stack_info)
        except Exception:  # noqa: BLE001 - logging must never raise
            pass
        return True


_FILTER: _RedactingFilter | None = None


def install_logging_filter(store: "KeyStore | None" = None) -> logging.Filter:
    """Attach the redacting filter to the root logger (and its handlers) once.

    The root logger alone is not enough: a record logged by a child logger still
    propagates its *original* args to the handlers' formatters, so the filter is
    added to handlers too (idempotent).
    """
    global _FILTER
    if _FILTER is None:
        _FILTER = _RedactingFilter()
    try:
        key_store = store if store is not None else KeyStore()
        set_logging_literals(key_store.literals())
    except Exception:  # noqa: BLE001 - an unreadable key file must not break boot
        pass
    root = logging.getLogger()
    if _FILTER not in root.filters:
        root.addFilter(_FILTER)
    for handler in root.handlers:
        if _FILTER not in handler.filters:
            handler.addFilter(_FILTER)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore",
                 "pacifica_obd"):
        logger = logging.getLogger(name)
        if _FILTER not in logger.filters:
            logger.addFilter(_FILTER)
    return _FILTER


# --------------------------------------------------------------------------- #
# the store
# --------------------------------------------------------------------------- #
class KeyStore:
    """Keys from the environment or the 0600 config file, never both leaked."""

    def __init__(self, path: Path | str | None = None, *, env: dict | None = None):
        self.path = Path(path) if path else config_path()
        self._env = os.environ if env is None else env
        self._load()

    def _load(self) -> None:
        raw = read_json_file(self.path)
        keys = raw.get("keys")
        keys = keys if isinstance(keys, dict) else {}
        self._keys = {str(k): str(v) for k, v in keys.items() if isinstance(v, str)}
        self._endpoints = key_endpoints({**raw, "keys": self._keys})

    # -- access ------------------------------------------------------------
    def _env_key(self, provider: str) -> tuple[str, str] | None:
        return next(((name, self._env[name]) for name in _ENV_KEYS.get(provider, ())
                     if self._env.get(name)), None)

    def get(self, provider: str) -> str | None:
        """The key in effect, to show or mask. To *send* one, use :meth:`key_for`."""
        found = self._env_key(provider)
        return found[1] if found else self._keys.get(provider)

    def key_for(self, provider: str | None, url: str | None) -> str | None:
        """The key for this provider **if** it was given for this endpoint, else None."""
        if not provider:
            return None
        found = self._env_key(provider)
        if found and same_endpoint(self._env_endpoint(provider, found[0]), url):
            return found[1]
        if same_endpoint(self._endpoints.get(provider), url):
            return self._keys.get(provider)
        return None

    def _env_endpoint(self, provider: str, name: str) -> str:
        """Where an environment key may go: the vendor's own address, or the base URL
        from the *same* environment. A base URL typed on a screen never moves it."""
        base = self._env.get("PACIFICA_OBD_AI_BASE_URL")
        chosen = (self._env.get("PACIFICA_OBD_AI_PROVIDER") or "").strip()
        own_name = name == "PACIFICA_OBD_AI_KEY_" + provider.upper()
        if base and (chosen == provider or (not chosen and own_name)):
            return base
        return _presets.default_base_url(provider)

    def refusal(self, provider: str | None, url: str | None) -> str | None:
        """Why the configured key is not used for ``url`` (None if it is, or there is none)."""
        if not provider or not self.get(provider) or self.key_for(provider, url):
            return None
        if self._env_key(provider):
            return ("the key from the environment is not sent to this address; set "
                    "PACIFICA_OBD_AI_PROVIDER and PACIFICA_OBD_AI_BASE_URL next to it")
        return "the saved key belongs to a different address; enter the key again for this one"

    def set(self, provider: str, key: str, endpoint: str | None = None) -> None:
        """Save a key for ``endpoint`` (default: the address the file has for it now)."""
        if not provider or not key:
            raise KeyStoreError("provider and key are required")
        self._keys[provider] = str(key)
        if endpoint is None:
            raw = read_json_file(self.path)
            endpoint = key_endpoints({**raw, "keys": {provider: key},
                                      "key_endpoints": {}})[provider]
        self._endpoints[provider] = endpoint
        self._persist()

    def delete(self, provider: str) -> bool:
        existed = provider in self._keys
        self._keys.pop(provider, None)
        self._endpoints.pop(provider, None)
        self._persist()
        return existed

    def configured(self, provider: str) -> bool:
        return bool(self.get(provider))

    def masked(self, provider: str) -> dict:
        """A hint only: ``{"configured": true, "hint": "…f3a2", "source": "file|env"}``."""
        found = self._env_key(provider)
        if found:
            return {"configured": True, "hint": _hint(found[1]), "source": "env"}
        value = self._keys.get(provider)
        if not value:
            return {"configured": False, "hint": None, "source": None}
        return {"configured": True, "hint": _hint(value), "source": "file"}

    def literals(self) -> tuple[str, ...]:
        """Every configured key value (file *and* environment), for redaction."""
        values = [v for v in self._keys.values() if v]
        for names in _ENV_KEYS.values():
            for name in names:
                value = self._env.get(name)
                if value:
                    values.append(value)
        # longest first, so a key that contains another is masked whole
        return tuple(sorted(set(values), key=len, reverse=True))

    def refresh_logging_literals(self) -> None:
        """Make a freshly set/rotated/removed key take effect in the log filter.

        Called after a key change: the startup snapshot would otherwise keep
        masking a retired key and fail to mask a brand-new one. It also re-attaches
        the filter to any handler created since startup. Previously registered
        literals are kept so an in-flight request's old key stays masked.
        """
        install_logging_filter(self)

    def redactor(self):
        """A ``str -> str`` that also masks this store's literal keys."""
        literals = self.literals()

        def _redact(value):
            return redact_text(value, literals)

        return _redact

    # -- persistence -------------------------------------------------------
    def _persist(self) -> None:
        raw = {}
        if self.path.exists():
            # Read strictly: never overwrite a config we could not read (a bad
            # read must not silently drop other fields or the keys themselves).
            raw = read_json_file(self.path)
        raw["keys"] = self._keys
        raw["key_endpoints"] = self._endpoints
        write_json_file(raw, self.path)


def _hint(value: str) -> str:
    value = str(value)
    if len(value) < 12:  # four characters of a short secret give too much away
        return "…"
    return "…" + value[-4:]
