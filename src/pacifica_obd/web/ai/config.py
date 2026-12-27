"""AI configuration: provider, model, privacy toggles and cost caps (design §5.5).

Owner decision §9.3 governs the defaults:

* **no provider configured** out of the box (with a one-click local shortcut);
* "send bus data to a remote model" **off**;
* VIN redaction **on**;
* conversation persistence **off**;
* reads are **cache-first**; live bus reads need an explicit setting.

Validation is deliberately strict and shared by the file, the environment and
the HTTP patch: a remote endpoint must be ``https://``, an ``http://`` endpoint
must be loopback, URL userinfo is refused (a credential belongs in the key
store), unknown providers are refused, and every numeric cap has a sane range.

The cost table is a small, dated estimate. It is never presented as a bill.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, replace
from urllib.parse import urlparse

from pacifica_obd.web.ai import presets as _presets

__all__ = ["AIConfig", "estimate_cost", "COST_TABLE_DATE", "PROVIDER_LABELS",
           "DEFAULT_BASE_URLS", "LOCAL_BASE_HOSTS"]

#: id -> label, derived from the preset registry so there is one source of truth.
PROVIDER_LABELS = dict(_presets.PROVIDER_LABELS)

#: provider id -> preset default endpoint (empty string = none baked in).
DEFAULT_BASE_URLS = {pid: p.default_base_url for pid, p in _presets.PRESETS.items()}

#: base_url hosts treated as local (no bus data leaves the machine).
LOCAL_BASE_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0"})

COST_TABLE_DATE = "2026-12"

#: model id prefix -> (USD per 1M input, USD per 1M output), list prices. The longest
#: match wins. A model that is not here has no estimate rather than a made-up one.
_COST_TABLE = {
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "o4-mini": (1.10, 4.40),
    "claude-opus-5-6": (4.00, 20.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-": (5.00, 25.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
}

_ENV = {
    "provider": "PACIFICA_OBD_AI_PROVIDER",
    "model": "PACIFICA_OBD_AI_MODEL",
    "base_url": "PACIFICA_OBD_AI_BASE_URL",
}

#: (min, max) for every numeric cap. A bound exists so a bad saved file or a
#: stray form value cannot ask for a billion output tokens.
_BOUNDS = {
    "max_tokens_per_conversation": (256, 10_000_000),
    "max_requests_per_minute": (1, 600),
    "max_output_tokens_per_request": (1, 131_072),
    "max_live_reads_per_turn": (0, 50),
}

#: ``None`` is meaningful for these: an explicit null clears the field.
_CLEARABLE = ("provider", "model", "base_url")


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _bool_field(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"{name} must be a boolean")


def _is_link_local(host: str | None) -> bool:
    """True for a link-local address (the cloud-metadata range).

    Normalises the alternative spellings a resolver accepts (integer, hex, octal,
    shorthand and IPv4-mapped IPv6) so they cannot slip past the check.
    """
    if not host:
        return False
    import ipaddress
    import socket

    candidates = []
    text = str(host).strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        candidates.append(ipaddress.ip_address(socket.inet_aton(text)))
    except (OSError, ValueError):
        pass
    try:
        address = ipaddress.ip_address(socket.inet_pton(socket.AF_INET6, text))
        candidates.append(address)
        if address.ipv4_mapped is not None:
            candidates.append(address.ipv4_mapped)
    except (OSError, ValueError):
        pass
    try:
        candidates.append(ipaddress.ip_address(text))
    except ValueError:
        pass
    return any(address.is_link_local for address in candidates)


@dataclass
class AIConfig:
    provider: str | None = None
    model: str = ""
    base_url: str | None = None
    #: None means "leave it to the provider": newer models reject the
    #: parameter outright, so it is only sent when the user sets one.
    temperature: float | None = None
    send_bus_data_to_remote: bool = False
    redact_vin: bool = True
    allow_live_bus: bool = False
    persist_conversations: bool = False
    force_local_only: bool = False
    max_tokens_per_conversation: int = 120000
    max_requests_per_minute: int = 20
    max_output_tokens_per_request: int = 2048
    max_live_reads_per_turn: int = 5
    keys: dict = field(default_factory=dict)

    # -- presets -----------------------------------------------------------
    def preset(self):
        return _presets.preset(self.provider)

    def effective_model(self) -> str:
        """The model the adapters will actually send (config wins, then preset)."""
        model = (self.model or "").strip()
        if model:
            return model
        found = self.preset()
        return found.default_model if found else ""

    def format(self) -> str:
        found = self.preset()
        return found.format if found else ""

    def requires_key(self) -> bool:
        found = self.preset()
        return bool(found.requires_key) if found else False

    # -- validation --------------------------------------------------------
    def normalize(self) -> "AIConfig":
        """Coerce field types from a file/env so validation sees real types.

        Raises :class:`ValueError` (never ``TypeError``) so the HTTP layer maps a
        bad saved value to a documented 400 rather than a 500.
        """
        if self.provider is not None:
            self.provider = str(self.provider).strip() or None
        if self.base_url is not None:
            self.base_url = str(self.base_url).strip() or None
        self.model = "" if self.model is None else str(self.model).strip()
        for name in ("send_bus_data_to_remote", "redact_vin", "allow_live_bus",
                     "persist_conversations", "force_local_only"):
            setattr(self, name, _bool_field(getattr(self, name), name))
        if self.temperature is None or str(self.temperature).strip() == "":
            self.temperature = None
        else:
            try:
                self.temperature = float(self.temperature)
            except (TypeError, ValueError) as exc:
                raise ValueError("temperature must be a number") from exc
        for name in _BOUNDS:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                try:
                    value = int(str(value))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{name} must be an integer") from exc
            setattr(self, name, int(value))
        return self

    def validate(self) -> "AIConfig":
        self.normalize()
        if self.provider is not None and self.provider not in PROVIDER_LABELS:
            raise ValueError(f"unknown provider: {self.provider!r}")
        if self.base_url is not None:
            parsed = urlparse(str(self.base_url))
            if parsed.scheme not in ("http", "https"):
                raise ValueError("base_url must be an http(s) URL")
            if not parsed.hostname:
                raise ValueError("base_url must include a host name")
            if parsed.username or parsed.password:
                raise ValueError(
                    "base_url must not contain credentials; use the key field instead"
                )
            if parsed.scheme == "http" and parsed.hostname not in LOCAL_BASE_HOSTS:
                raise ValueError(
                    "an http:// base_url is only allowed for a loopback host; "
                    "use https:// for a remote endpoint"
                )
            if _is_link_local(parsed.hostname):
                raise ValueError(
                    "a link-local/metadata address is not a valid AI endpoint"
                )
        if self.provider and self.provider != "fake" and not self.effective_model():
            raise ValueError("a model id is required once a provider is chosen")
        if self.temperature is not None and not 0.0 <= float(self.temperature) <= 2.0:
            raise ValueError("temperature must be between 0 and 2, or blank")
        for name, (low, high) in _BOUNDS.items():
            value = int(getattr(self, name))
            if value < low or value > high:
                raise ValueError(f"{name} must be between {low} and {high}")
        return self

    def url(self) -> str | None:
        found = self.preset()
        if found is not None and found.format == _presets.FAKE_FORMAT:
            return None
        if self.base_url:
            return self.base_url
        return _presets.default_base_url(self.provider) or None

    def is_local(self) -> bool:
        """True when traffic stays on this machine (a local server or the fake)."""
        found = self.preset()
        if found is not None and found.format == _presets.FAKE_FORMAT:
            return True
        url = self.url() or ""
        if not url:
            # No endpoint yet: fall back to the preset hint.
            return bool(found.local) if found else False
        try:
            host = urlparse(url).hostname or ""
        except ValueError:
            return False
        return host in LOCAL_BASE_HOSTS

    def same_target(self, other: "AIConfig") -> bool:
        """True if both send to the same provider at the same address."""
        from pacifica_obd.web.ai.keys import same_endpoint

        try:
            return self.provider == other.provider and (
                self.url() == other.url() or same_endpoint(self.url(), other.url()))
        except ValueError:  # an address that cannot be read; validate() says so
            return False

    def ask_again(self, before: "AIConfig") -> bool:
        """Turn off what the user allowed for another provider or address.

        Permission to send the car's data, or its VIN, was given to one company. A
        value that differs from ``before`` was chosen together with the new target, so
        it stays. Returns True if anything was turned off.
        """
        if self.same_target(before):
            return False
        data = self.send_bus_data_to_remote and before.send_bus_data_to_remote
        vin = not self.redact_vin and not before.redact_vin
        if data:
            self.send_bus_data_to_remote = False
        if vin:
            self.redact_vin = True
        return data or vin

    # -- serialisation -----------------------------------------------------
    def to_dict(self, *, include_keys: bool = True) -> dict:
        data = asdict(self)
        if not include_keys:
            data.pop("keys", None)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "AIConfig":
        allowed = {key: value for key, value in (data or {}).items()
                   if key in cls.__dataclass_fields__}
        if "keys" in allowed and not isinstance(allowed["keys"], dict):
            allowed.pop("keys")
        return cls(**allowed)

    def patch(self, patch: dict) -> "AIConfig":
        """Apply a partial update.

        A key that is **present** is applied even when its value is ``None`` (so
        an explicit null can clear a field); a key that is absent is left alone.
        ``keys`` is never patched here — secrets go through the key store.
        """
        allowed = {key: value for key, value in (patch or {}).items()
                   if key in self.__dataclass_fields__ and key != "keys"}
        return replace(self, **allowed)

    # -- env + file --------------------------------------------------------
    @classmethod
    def load(cls, path=None, *, env=None) -> "AIConfig":
        from pacifica_obd.web.ai.keys import read_json_file

        env = os.environ if env is None else env
        raw = {}
        try:
            raw = read_json_file(path)
        except Exception:  # noqa: BLE001 - a broken file must not crash the server
            raw = {}
        data = {key: value for key, value in raw.items() if key != "keys"}
        data.pop("keys", None)
        try:
            config = cls.from_dict(data).normalize()
        except ValueError:
            # A single bad field must not make the whole file unreadable; keep
            # the raw value so validate() can report it with a clear message.
            config = cls.from_dict(data)
        chosen = env.get(_ENV["provider"])
        if _as_bool(env.get("PACIFICA_OBD_AI_OFFLINE")):
            chosen = "fake"
        in_file = replace(config)
        if chosen and config.provider and chosen != config.provider:
            # The saved model and address belong to the provider in the file.
            config.model, config.base_url = "", None
        for field_name, env_name in _ENV.items():
            value = env.get(env_name)
            if value:
                setattr(config, field_name, value)
        if chosen == "fake":
            config.provider = "fake"
            config.model = config.model or "fake-1"
        if in_file.provider:
            config.ask_again(in_file)
        return config

    def save(self, path=None) -> None:
        from pacifica_obd.web.ai.keys import key_endpoints, read_json_file, write_json_file

        try:
            raw = read_json_file(path)
        except Exception as exc:  # noqa: BLE001
            # Refuse rather than overwrite: an unreadable file may still hold the
            # user's keys, and silently replacing it with this class's fields would
            # destroy them (the cache store already refuses; this is the other half).
            from pacifica_obd.web.ai.keys import KeyStoreError

            raise KeyStoreError(
                "the AI configuration could not be read, so it was not overwritten "
                f"(it may still hold your keys): {exc}") from exc
        # Start from what is already on disk and overlay the fields this class
        # owns: the file also holds the model-list cache, which must survive a
        # config save (an earlier version dropped it on every Save AI settings).
        data = dict(raw)
        data.update(self.to_dict(include_keys=False))
        data["keys"] = raw.get("keys") or self.keys or {}
        # Work out where each key belongs from the *old* file, so that saving a new
        # address does not approve an existing key for it. Only a key that has never
        # had an address takes the first one saved for its provider.
        endpoints = key_endpoints({**raw, "keys": data["keys"]})
        if endpoints.get(self.provider or "") == "":
            endpoints[self.provider] = self.url() or ""
        data["key_endpoints"] = endpoints
        write_json_file(data, path)


def estimate_cost(model: str, input_tokens: int, output_tokens: int, *,
                  local: bool = False) -> float | None:
    """Approximate USD from a small dated table; None when the model is not in it."""
    if local:
        return 0.0
    # A gateway may put the vendor in front: "openai/gpt-4o-mini".
    name = (model or "").lower().rsplit("/", 1)[-1]
    match = max((key for key in _COST_TABLE if name.startswith(key)), key=len, default=None)
    if match is None:
        return None
    in_rate, out_rate = _COST_TABLE[match]
    return round(input_tokens / 1_000_000 * in_rate + output_tokens / 1_000_000 * out_rate, 6)
