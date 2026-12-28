"""AI routes: config, keys, the read-only tool surface and streaming chat (§5).

Privacy defaults come straight from the owner decision §9.3: no provider out of
the box, remote bus data **off**, VIN redaction **on**, conversation persistence
**off**, cache-first reads. A remote provider with consent off simply receives no
vehicle context (the plain chat still works); a *task* that is defined by vehicle
data refuses with 403 instead of silently sending the user's car to the cloud.

The assistant has no write route: it cannot reach ``/api/security`` or
``/api/writes``, its tool registry is read-only (asserted by a test), and every
tool result is fenced as untrusted before it reaches a model.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field

from pacifica_obd.store import Store, db_path, logging_enabled
from pacifica_obd.verdict import DO_NOT_DRIVE
from pacifica_obd.web import deps, errors
from pacifica_obd.web.ai import backend as ai_backend
from pacifica_obd.web.ai import config as ai_config
from pacifica_obd.web.ai import evidence as ai_evidence
from pacifica_obd.web.ai import keys as ai_keys
from pacifica_obd.web.ai import models_cache as ai_models
from pacifica_obd.web.ai import presets as ai_presets
from pacifica_obd.web.ai import prompts as ai_prompts
from pacifica_obd.web.ai import redact as ai_redact
from pacifica_obd.web.ai import tools as ai_tools
from pacifica_obd.web.ai.chat import ChatEngine, RateLimiter
from pacifica_obd.web.ai.memory import Conversation, ConversationMemory
from pacifica_obd.web.ai.providers import (
    Message,
    ProviderError,
    build_provider,
    effective_model,
)
from pacifica_obd.web.schemas import (
    AIChatRequest,
    AIConfigPatch,
    AIKeyRequest,
    AISelectRequest,
    AITaskRequest,
    AITestRequest,
)

router = APIRouter()

TASKS = ("explain", "diagnose", "report", "compare", "pretrip")

#: How long the connection test may take, and how many models it will name.
TEST_TIMEOUT_S = 8.0
TEST_MODEL_LIMIT = 50


class AIKeyWithAddress(AIKeyRequest):
    """A key, and optionally the address typed next to it that it is meant for."""

    base_url: str | None = None


class AITaskWithChecks(AITaskRequest):
    """``checks``: the results of a pre-trip check that was just run (the body of
    ``POST /api/pretrip/verdict``). A stored session has no readiness."""

    checks: dict | None = None
    #: When the check was made, so that a newer scan is not judged by an older check.
    checks_at: str | None = Field(default=None, max_length=40)


class AIPreviewRequest(AITaskWithChecks):
    """What the chat or a task would be sent, plus which of the two it is."""

    task: str | None = None
    context: dict | None = None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
# A key file that cannot be used raises KeyStoreError; the app answers that for every
# route with an error that says what is wrong with the file.
def _keystore() -> ai_keys.KeyStore:
    return ai_keys.KeyStore()


def _load_config() -> ai_config.AIConfig:
    return ai_config.AIConfig.load()


def _scrubber(config, store: ai_keys.KeyStore):
    """``str -> str`` for anything shown, stored or sent: keys always, VINs if set."""
    keys, vins = store.literals(), bool(config.redact_vin)
    return lambda text: ai_redact.scrub(text, keys=keys, enabled=vins)


def _object_scrubber(config, store: ai_keys.KeyStore):
    """The same for every string in a JSON-shaped value."""
    keys, vins = store.literals(), bool(config.redact_vin)
    return lambda value: ai_redact.scrub_obj(value, keys=keys, enabled=vins)


def _memory(request: Request) -> ConversationMemory:
    memory = getattr(request.app.state, "ai_memory", None)
    if memory is None:
        memory = request.app.state.ai_memory = ConversationMemory()
    return memory


def _validated_config() -> ai_config.AIConfig:
    config = ai_config.AIConfig.load()
    try:
        return config.validate()
    except ValueError as exc:
        raise errors.validation(str(exc)) from exc


def _rate_limiter(request: Request, config) -> RateLimiter:
    limiter = getattr(request.app.state, "ai_rate_limiter", None)
    if limiter is None or limiter.per_minute != int(config.max_requests_per_minute):
        limiter = RateLimiter(config.max_requests_per_minute)
        request.app.state.ai_rate_limiter = limiter
    return limiter


def _key_problem(config, store: ai_keys.KeyStore) -> tuple[str, str] | None:
    """``(code, message)`` if this provider needs a key that may be sent to its address."""
    found = config.preset()
    # A key is only mandatory for a preset that declares one (the hosted vendors). A
    # local server or a custom proxy may legitimately accept none; in that case a 401
    # from the server becomes an actionable `auth` error.
    if found is None or not found.requires_key or store.key_for(config.provider, config.url()):
        return None
    refusal = store.refusal(config.provider, config.url())
    if refusal:
        return "key_for_other_address", refusal
    return "no_key", f"no API key is configured for {found.label}"


def _require_key(config, store: ai_keys.KeyStore) -> None:
    problem = _key_problem(config, store)
    if problem:
        raise errors.ApiError(problem[0], "validation", problem[1], http_status=400,
                              detail={"hint": "POST /api/ai/keys", "provider": config.provider})


def _build(config, store: ai_keys.KeyStore):
    """The provider with its key. The only place where the two meet, so that a key
    never goes to an address it was not saved for."""
    return build_provider(config, key=store.key_for(config.provider, config.url()))


def _require_provider(config) -> None:
    if not config.provider:
        raise errors.ApiError("no_provider", "validation",
                              "no AI provider is configured; open Settings → AI",
                              http_status=400)


def _require_consent(config, asked: _Question) -> None:
    """Refuse a request that the privacy settings do not allow."""
    if config.force_local_only and not config.is_local():
        raise errors.ApiError("local_only", "refused",
                              "local-only mode is on: a remote provider cannot be used",
                              http_status=403)
    # Bus-data consent gates *everything*, including tool-calling: a cache-first
    # tool still returns stored vehicle data, so with a remote provider and consent
    # off the tool loop must be refused, not merely stripped of its evidence pack.
    if (asked.task or asked.selection or asked.tools) and not _may_send_vehicle_data(config):
        raise errors.ApiError(
            "remote_context_not_allowed", "refused",
            "this request needs the vehicle's data, and sending bus data to a remote "
            "model is off",
            http_status=403,
            detail={"hint": "enable it in Settings → AI, or use a local model"},
        )


def _provider_or_400(config, store: ai_keys.KeyStore):
    _require_provider(config)
    _require_key(config, store)
    try:
        return _build(config, store)
    except ProviderError as exc:
        raise errors.ApiError(exc.code, "validation", exc.message, http_status=400) from exc


#: The setup states a screen must tell apart (design §5.5). They are the whole
#: point of the audit that produced them: "a key is saved" and "a provider is
#: configured" are **different** facts, and only a provider can serve a chat.
#:
#: ``unconfigured``         — no provider and no key saved: nothing to use yet;
#: ``key_without_provider`` — a key exists (file *or* environment) but no provider
#:                            is selected, so the key is present and useless;
#: ``provider_without_key`` — a provider is selected that requires a key and none
#:                            is saved for it, or only one for another address
#:                            (then ``state_reason`` says so);
#: ``ready``                — a provider is selected, its key situation is complete
#:                            and the configuration validates;
#: ``invalid``              — a provider is selected but the saved configuration
#:                            cannot be used (unknown provider, missing model, bad
#:                            base URL); ``state_reason`` says which in prose.
AI_SETUP_STATES = ("unconfigured", "key_without_provider",
                   "provider_without_key", "ready", "invalid")


def _safe_reason(exc: Exception) -> str:
    """A human reason that never echoes a configured value — or a key.

    Validation messages are normally built by Web-Framework code and can include
    a URL or a free-text field; a key can end up in either. The key store's
    redactor would catch a key-shaped string, but a proxy token in a query string
    has no key shape. These fixed phrases say what to fix without repeating any
    value from the request or the file.
    """
    text = str(exc)
    if "model" in text:
        return "a model id is required before this provider can be used"
    if "base_url" in text:
        return "the base URL is not valid for this provider"
    if "provider" in text:
        return "the selected provider is not available"
    if "temperature" in text:
        return "the temperature setting is out of range"
    for name in ("max_tokens_per_conversation", "max_requests_per_minute",
                 "max_output_tokens_per_request", "max_live_reads_per_turn"):
        if name in text:
            return f"{name} is out of range"
    return "the saved configuration needs attention"


def _setup_state(config, store: ai_keys.KeyStore) -> dict:
    """State the UI needs, computed from the *same* store the payload reports.

    A key can be present with no provider selected — the owner's trap — and that
    key can come from the environment rather than the file, so the state is
    derived from :meth:`KeyStore.masked` (which checks both) rather than from the
    file alone. ``saved_key_providers`` lets a screen name every key it holds, and
    ``suggested_provider`` is the id to offer a one-click "Use <label>" action for
    (the saved-key provider, or the selected provider that is missing its key).
    """
    saved = [pid for pid in ai_presets.PRESETS if store.masked(pid)["configured"]]
    if not config.provider:
        if saved:
            return {"state": "key_without_provider", "saved_key_providers": saved,
                    "suggested_provider": saved[0], "state_reason": None}
        return {"state": "unconfigured", "saved_key_providers": [],
                "suggested_provider": None, "state_reason": None}
    found = ai_presets.preset(config.provider)
    if _key_problem(config, store):
        return {"state": "provider_without_key", "saved_key_providers": saved,
                "suggested_provider": config.provider,
                "state_reason": store.refusal(config.provider, config.url())}
    if found is None:
        return {"state": "invalid", "saved_key_providers": saved,
                "suggested_provider": config.provider,
                "state_reason": "the selected provider is not available"}
    try:
        # The config endpoint is read-only, but "ready" must mean *usable*: a
        # provider with no model (vllm/openai_compat) or a bad cap is not ready.
        config.validate()
    except (ValueError, TypeError) as exc:
        return {"state": "invalid", "saved_key_providers": saved,
                "suggested_provider": config.provider,
                "state_reason": _safe_reason(exc)}
    return {"state": "ready", "saved_key_providers": saved,
            "suggested_provider": None, "state_reason": None}


def _public_config(config, store: ai_keys.KeyStore) -> dict:
    redact = store.redactor()
    data = config.to_dict(include_keys=False)
    # A URL can carry a query-string credential; scrub the configured literals
    # before echoing any of it back to the browser. The raw `model` is scrubbed
    # too: a user can paste a key into any free-text field.
    data["model"] = redact(config.model) if config.model else config.model
    data["base_url"] = redact(config.base_url) if config.base_url else config.base_url
    data["url"] = redact(config.url()) if config.url() else config.url()
    data["is_local"] = config.is_local()
    # With recording off nothing is saved, whatever ``persist_conversations`` says.
    data["recording"] = logging_enabled()
    data["effective_model"] = redact(config.effective_model())
    data["effective_base_url"] = redact(config.url()) if config.url() else None
    data["format"] = config.format()
    data["requires_key"] = config.requires_key()
    data["preset"] = config.preset().as_dict() if config.preset() else None
    data["keys"] = {name: store.masked(name) for name in ai_presets.PRESETS}
    # Set when a key exists but is not sent to the address in use, and why.
    data["key_notice"] = store.refusal(config.provider, config.url())
    data["provider_labels"] = dict(ai_presets.PROVIDER_LABELS)
    data["defaults"] = {"base_urls": dict(ai_config.DEFAULT_BASE_URLS),
                        "models": {pid: preset.default_model
                                   for pid, preset in ai_presets.PRESETS.items()}}
    data["cost_table_date"] = ai_config.COST_TABLE_DATE
    data["local_base_hosts"] = sorted(ai_config.LOCAL_BASE_HOSTS)
    data.update(_setup_state(config, store))
    # A provider id is normally a small known token, but a hand-edited file or an
    # environment override can put anything there. Scrub it like every other
    # externally sourced string so a key pasted into the wrong field cannot come
    # back out of this read-only endpoint.
    if data.get("provider"):
        data["provider"] = redact(data["provider"])
    if data.get("suggested_provider"):
        data["suggested_provider"] = redact(data["suggested_provider"])
    return data


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def _runner(request: Request):
    worker = deps.get_worker(request)

    async def run(name, fn):
        return await deps.run_job(worker, name, fn, exclusive=True, timeout_s=120.0)

    return worker, run


# --------------------------------------------------------------------------- #
# config + keys
# --------------------------------------------------------------------------- #
@router.get("/ai/providers", summary="Provider registry with presets (no network, no keys)")
async def providers():
    store = _keystore()
    config = _load_config()
    redact = store.redactor()
    rows = []
    for provider_id, found in ai_presets.PRESETS.items():
        masked = store.masked(provider_id)
        selected = provider_id == config.provider
        rows.append({
            **found.as_dict(),
            "selected": selected,
            "key": masked,
            "available": bool(masked["configured"]) or found.format == "fake"
                         or (selected and config.is_local()) or not found.requires_key,
        })
    return {"providers": rows, "cost_table_date": ai_config.COST_TABLE_DATE,
            "configured_provider": redact(config.provider) if config.provider else config.provider}


@router.get("/ai/config", summary="Current AI configuration (never a key)")
async def get_config():
    config = _load_config()
    return _public_config(config, _keystore())


@router.put("/ai/config", summary="Patch the AI configuration (secrets go elsewhere)")
async def put_config(request: Request, body: AIConfigPatch):
    _keystore()  # an unreadable file is reported before anything is changed
    effective = _load_config()
    # `exclude_unset` distinguishes "field omitted" from "explicit null": a null
    # on provider/model/base_url clears the field (so a reset is possible).
    patch = body.model_dump(exclude_unset=True)
    clearable = {"provider", "model", "base_url"}
    patch = {key: value for key, value in patch.items()
             if value is not None or key in clearable}
    # Switching provider on the settings form must not carry the previous endpoint
    # (or its model) over: the stored key for the new provider would then be sent
    # to a URL that was only ever approved for the old one. Only an explicitly
    # supplied model/base_url survives a switch.
    previous = effective.provider
    new_provider = patch.get("provider", previous)
    if new_provider and new_provider != previous and "provider" in patch:
        preset = ai_presets.preset(new_provider)
        if preset is not None:
            if "model" not in patch:
                patch["model"] = preset.default_model or ""
            if "base_url" not in patch:
                patch["base_url"] = preset.default_base_url or None
    elif "provider" in patch and not new_provider:
        # Without a provider, its address must not wait for the next one.
        patch = {"model": "", "base_url": None, **patch}
    try:
        # Validate the *effective* view (file + environment): that is what a chat
        # would use, and the environment may satisfy a field the file leaves empty.
        updated = effective.patch(patch).validate()
    except (ValueError, TypeError) as exc:
        raise errors.validation(str(exc)) from exc
    # Persist the patch onto the *file-only* config: an environment override in
    # effect for this process must never be copied into the file by an unrelated save.
    before = _persisted_config()
    saved = before.patch(patch)
    asks_again = saved.ask_again(before)
    saved.save()
    # A model list belongs to one provider + endpoint; if either moved, the cached
    # list is no longer about the configuration being used.
    if "provider" in patch or "base_url" in patch:
        ai_models.clear(effective.provider or updated.provider)
    return {**_public_config(_load_config(), _keystore()), **_consent_notice(asks_again)}


def _consent_notice(asks_again: bool) -> dict:
    """What a screen has to tell the user after the provider or its address changed."""
    return {"consent_reset": asks_again, "consent_notice": (
        "The provider changed, so sending car data is off and the VIN is hidden again. "
        "Turn them on in Settings if you want that for this provider too."
        if asks_again else None)}


def _persisted_config() -> ai_config.AIConfig:
    """The configuration as stored on disk, without environment overrides.

    Environment values are runtime overrides. A write path must never copy them
    into the file just because they were in effect for this process: saving a key
    while ``PACIFICA_OBD_AI_PROVIDER`` was set for a one-off run must not make
    that provider permanent.
    """
    return ai_config.AIConfig.load(env={})


def _fill_preset_defaults(config, preset) -> ai_config.AIConfig:
    """Fill ``model``/``base_url`` from the preset only where they are empty."""
    filled: dict = {}
    if not (config.model or "").strip() and preset and preset.default_model:
        filled["model"] = preset.default_model
    if not (config.base_url or "").strip() and preset and preset.default_base_url:
        filled["base_url"] = preset.default_base_url
    return config.patch(filled) if filled else config


def _needs_base_url(config, preset) -> bool:
    """True when a non-fake preset has no default endpoint and none is set.

    ``AIConfig.validate`` does not require a base URL (a local adapter can have a
    built-in fallback), but a *selection* of a generic endpoint with no URL would
    leave a key pointed at a placeholder. The selection paths refuse it; the
    settings form already enforces the same rule.
    """
    return (preset is not None and preset.format != ai_presets.FAKE_FORMAT
            and not preset.default_base_url
            and not (config.base_url or "").strip())


def _select_provider_for_key(provider: str, typed_url: str | None = None) -> dict:
    """Make a freshly saved key usable, without ever switching a chosen provider.

    Saving a key for a provider must be enough to *use* that provider: when no
    provider is configured yet, the saved provider is selected and any empty
    ``model``/``base_url`` is filled from the preset defaults. When a **different**
    provider is already configured the selection is left untouched and the caller
    gets a hint to offer in the UI ("another provider is configured") — a silent
    switch would edit a config the user set on another screen.

    Decisions use the *effective* configuration (file + environment) but writes
    target the **file** configuration only. Only empty fields are filled, so a
    saved model or a custom base URL is never clobbered, except by an address typed
    together with the key: the key only works there. Returns
    ``{"selected": bool, "reason": str | None}`` and never raises: a preset with
    no default model (a custom endpoint) still needs one, so the call reports that
    instead of storing a configuration the config endpoint would reject.
    """
    def outcome() -> dict:
        """Selected, unless the address in use (the environment may set it) is another
        than the one this key was typed for."""
        if typed_url and not ai_keys.same_endpoint(_load_config().url(), typed_url):
            return {"selected": False,
                    "reason": "the key is for a different address than the one in use"}
        return {"selected": True, "reason": None}

    effective = _load_config()
    if effective.provider and effective.provider != provider:
        return {"selected": False, "reason": "another provider is configured"}
    preset = ai_presets.preset(provider)
    saved = _persisted_config()
    if saved.provider and saved.provider != provider:
        # The file names another provider; an environment override is what makes
        # this key usable right now. The key works, but do not rewrite the choice
        # the file already holds.
        return outcome()
    candidate = saved if saved.provider else saved.patch({"provider": provider})
    if typed_url and not ai_keys.same_endpoint(candidate.url(), typed_url):
        candidate = candidate.patch({"base_url": typed_url})
    candidate = _fill_preset_defaults(candidate, preset)
    if _needs_base_url(candidate, preset):
        return {"selected": False, "reason": "a base URL is required for this provider"}
    try:
        candidate.validate()
    except (ValueError, TypeError) as exc:
        return {"selected": False, "reason": _safe_reason(exc)}
    asks_again = candidate.ask_again(saved)
    if candidate != saved:
        try:
            candidate.save()
        except ai_keys.KeyStoreError as exc:
            return {"selected": False, "reason": _safe_reason(exc)}
    return {**outcome(), **_consent_notice(asks_again)}


@router.post("/ai/select", summary="Select a provider (fills empty preset defaults)")
async def select_provider(body: AISelectRequest):
    """Select a provider explicitly — the UI's "Use <provider>" action.

    Unlike saving a key, this *is* the user asking to switch, so the persisted
    provider becomes ``body.provider``. ``model``/``base_url`` are preserved when
    they already belong to this provider; on a switch the new preset's defaults
    replace **both** (including an empty default, so the old provider's model or
    endpoint is never reused). A first selection preserves values already typed
    and fills only the gaps. Only the file is written: environment overrides are
    runtime values, never persisted. The full public config is returned so the
    caller can re-render in one round trip.
    """
    provider = body.provider.strip()
    if provider not in ai_presets.PRESETS:
        raise errors.validation(f"unknown provider: {provider!r}")
    preset = ai_presets.preset(provider)
    saved = _persisted_config()
    candidate = saved.patch({"provider": provider})
    if saved.provider is None:
        # Nothing was selected before: a model/base_url already in the file was
        # typed for this pending choice, so preserve it and fill only the gaps.
        candidate = _fill_preset_defaults(candidate, preset)
    elif saved.provider != provider:
        # Switching: both fields belonged to the old provider, so replace both
        # with the new preset's defaults — even when they are empty.
        candidate = candidate.patch({"model": preset.default_model or "",
                                     "base_url": preset.default_base_url or None})
    else:
        candidate = _fill_preset_defaults(candidate, preset)
    if _needs_base_url(candidate, preset):
        raise errors.validation("a base URL is required for this provider")
    try:
        updated = candidate.validate()
    except (ValueError, TypeError) as exc:
        raise errors.validation(_safe_reason(exc)) from exc
    asks_again = updated.ask_again(saved)
    updated.save()
    if saved.provider != updated.provider or saved.base_url != updated.base_url:
        ai_models.clear(updated.provider)
    return {**_public_config(_load_config(), _keystore()), **_consent_notice(asks_again)}


def _address_for_key(provider: str, typed: str | None) -> str:
    """The endpoint a new key is for: the one typed with it, else the one in use."""
    if typed and typed.strip():
        try:
            return ai_config.AIConfig(provider=provider, model="-", base_url=typed
                                      ).validate().url() or ""
        except ValueError as exc:
            raise errors.validation(str(exc)) from exc
    config = _load_config()
    if config.provider in (None, provider) and config.base_url:
        return config.base_url
    return ai_presets.default_base_url(provider)


@router.post("/ai/keys", summary="Set a provider key (write-only; returns a hint)")
async def set_key(body: AIKeyWithAddress):
    provider = body.provider.strip()
    if provider not in ai_presets.PRESETS:
        raise errors.validation(f"unknown provider: {provider!r}")
    store = _keystore()
    endpoint = _address_for_key(provider, body.base_url)
    store.set(provider, body.key, endpoint)
    # A fresh key must be masked by the log filter immediately, not at the next restart.
    store.refresh_logging_literals()
    ai_models.clear(provider)
    selection = _select_provider_for_key(
        provider, endpoint if (body.base_url or "").strip() else None)
    # Never echo the key back; a masked hint only. `selected`/`reason` are additive
    # (the response keeps `provider` and `key`), so an older client still works and
    # a newer one can offer "Use <label> instead" when the switch was refused.
    return {"provider": provider, "key": store.masked(provider),
            **_consent_notice(False), **selection}


@router.delete("/ai/keys/{provider}", summary="Remove a provider key")
async def delete_key(provider: str):
    if provider not in ai_presets.PRESETS:
        raise errors.validation(f"unknown provider: {provider!r}")
    store = _keystore()
    removed = store.delete(provider)
    try:
        store.refresh_logging_literals()
    except Exception:  # noqa: BLE001 - logging is best-effort
        pass
    ai_models.clear(provider)
    return {"provider": provider, "removed": removed}


@router.post("/ai/test", summary="Validate a configuration without starting a chat")
async def test_connection(body: AITestRequest):
    """Check the (possibly unsaved) configuration, and optionally probe it.

    Never returns a provider's response body, never logs the key, and never
    spends more than a handful of tokens: the probe lists models, or — when the
    endpoint has no model list — sends a single ``max_tokens=1`` ping.
    """
    saved = base = _load_config()
    overrides = body.model_dump(exclude_unset=True, exclude={"probe"})
    overrides = {key: value for key, value in overrides.items()
                 if value is not None or key in ("provider", "model", "base_url")}
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "", **extra) -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail, **extra})
        return bool(ok)

    chosen = overrides.get("provider") or base.provider
    if chosen != base.provider:
        # The saved model and address belong to the saved provider.
        base = base.patch({"model": "", "base_url": None})
    try:
        config = base.patch(overrides).validate()
    except (ValueError, TypeError) as exc:
        return {"ok": False, "checks": checks, "models": [],
                "error": {"code": "validation", "message": str(exc)}}

    found = config.preset()
    store = _keystore()

    redact = store.redactor()
    key = store.key_for(config.provider, config.url())
    refusal = store.refusal(config.provider, config.url())
    result = {
        "ok": True,
        "provider": config.provider,
        "label": found.label if found else None,
        "format": config.format(),
        "local": config.is_local(),
        "model": redact(effective_model(config)),
        "base_url": redact(config.url()) if config.url() else None,
        "requires_key": config.requires_key(),
        "key": store.masked(config.provider) if config.provider else None,
        "probed": bool(body.probe),
        "checks": checks,
        "models": [],
        "error": None,
    }

    def fail(check_name: str, code: str, message: str) -> None:
        check(check_name, False, message, code=code)
        result["ok"] = False
        result["error"] = {"code": code, "message": message}

    # A stored key only goes to the address it was saved for. For an address that is
    # not saved, say so and stop, rather than trying it without the key: the answer
    # would be about something the user did not ask. Without this the test is a way to
    # have a key sent anywhere, since the caller chooses the URL.
    if refusal and not (config.provider == saved.provider
                        and ai_keys.same_endpoint(config.url(), saved.url())):
        fail("endpoint", "endpoint_not_saved",
             "save the base URL before testing, then enter the key for it: a stored key is "
             "only sent to the address it was saved for")
        return result

    if not config.provider:
        check("configuration", False, "no provider is selected")
        result["ok"] = False
        return result
    check("configuration", True,
          f"{found.label} · {config.format()} · {'local' if config.is_local() else 'remote'}")

    problem = _key_problem(config, store)
    if problem:
        fail("key", *problem)
        return result
    if key:
        masked = store.masked(config.provider)
        check("key", True, f"configured ({masked.get('source')}, {masked.get('hint')})")
    else:
        check("key", True, refusal or "not required for this provider")

    if not body.probe:
        return result

    try:
        provider = _build(config, store)
    except ProviderError as exc:
        fail("provider", exc.code, exc.message)
        return result

    # One overall budget for the whole probe, so discovery + ping cannot sum to
    # double the advertised timeout.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TEST_TIMEOUT_S

    async def bounded(coro):
        remaining = max(0.1, deadline - loop.time())
        return await asyncio.wait_for(coro, remaining)

    model = effective_model(config)

    def redact_models(models) -> list[str]:
        return [redact(info.id) for info in models][:TEST_MODEL_LIMIT]

    try:
        if getattr(provider, "supports_model_discovery", True):
            models = await bounded(provider.list_models())
            result["models"] = redact_models(models)
            check("endpoint", True, f"reachable; {len(models)} model(s)")
            # Remember the listing (and the endpoint it came from) so the settings
            # screen can offer it without another round trip.
            ai_models.store(config.provider, config.url(),
                            models=[{"id": info.id, "name": getattr(info, "name", None)}
                                    for info in models],
                            supported=True)
        else:
            # No model-discovery API: a 1-token ping is the only honest proof of reachability.
            ai_models.store(config.provider, config.url(), models=[],
                            supported=False,
                            reason="this provider has no model-listing endpoint")
            await bounded(_ping(provider, model))
            check("endpoint", True, "reachable (no model list; a 1-token ping succeeded)")
    except ProviderError as exc:
        if exc.code == "bad_request" and getattr(provider, "supports_model_discovery", True):
            # The server may simply have no /models route; a 1-token ping proves
            # the chat path instead.
            ai_models.store(config.provider, config.url(), models=[],
                            supported=False,
                            reason="this endpoint does not advertise a model list")
            try:
                await bounded(_ping(provider, model))
                check("endpoint", True,
                      "reachable (no model list; a 1-token ping succeeded)")
            except ProviderError as ping_exc:
                fail("endpoint", ping_exc.code, ping_exc.message)
            except asyncio.TimeoutError:
                fail("endpoint", "timeout", "the provider did not answer in time")
            except Exception:  # noqa: BLE001 - never echo a fragment of the response
                fail("endpoint", "internal", "the provider test failed")
        else:
            fail("endpoint", exc.code, exc.message)
    except asyncio.TimeoutError:
        fail("endpoint", "timeout", "the provider did not answer in time")
    except Exception:  # noqa: BLE001 - never leak a raw traceback or a body fragment
        fail("endpoint", "internal", "the provider test failed")
    finally:
        try:
            await provider.aclose()
        except Exception:  # noqa: BLE001
            pass
    return result


async def _ping(provider, model: str) -> None:
    """One cheap request that proves the chat path works (bounded by the caller).

    Consumes the stream to a terminal event: a provider that yields one token and
    then errors must not be reported as reachable.
    """
    from pacifica_obd.web.ai.providers import ChatRequest, Done

    request = ChatRequest(model=model, system="Reply with a single character.",
                          messages=[Message(role="user", content="ping")],
                          max_output_tokens=1)
    async for event in provider.stream(request):
        if isinstance(event, ProviderError):
            raise event
        if isinstance(event, Done):
            # A cut-off answer is what one token gives; a broken-off stream is not.
            if event.reason in ("error", "cancelled", "budget", "rate_limit", "incomplete"):
                raise ProviderError("unavailable",
                                    "the provider did not complete the probe")
            return
    raise ProviderError("bad_request", "the provider did not complete a stream")


@router.get("/ai/models", summary="Model list for the configured (or a candidate) provider")
async def list_models(provider: str | None = None, base_url: str | None = None,
                      refresh: bool = False):
    """Return the discovered model list, the preset's suggestions, and freshness.

    Cached by default (no network): a listing costs a round trip, so it is fetched
    only when asked for. ``refresh=1`` re-probes the provider — which needs a saved
    configuration and, for a hosted provider, a key — and stores the result. When
    listing is unavailable the entry explains why, and the suggestions are returned
    regardless, so the model field is never empty.
    """
    config = _validated_config()
    store = _keystore()

    wanted_provider = (provider or config.provider or "").strip().lower() or None
    if wanted_provider is not None and wanted_provider not in ai_presets.PRESETS:
        raise errors.validation(f"unknown provider: {wanted_provider!r}")
    preset = ai_presets.preset(wanted_provider)
    wanted_url = (base_url or (config.url() if wanted_provider == config.provider else None)
                  or (preset.default_base_url if preset else None))

    entry = ai_models.read_entry(wanted_provider, wanted_url)
    payload = {
        "provider": wanted_provider,
        "label": preset.label if preset else None,
        "base_url": store.redactor()(wanted_url) if wanted_url else wanted_url,
        "suggested": list(preset.example_models) if preset else [],
        "discovered": [],
        "supported": None,
        "reason": None,
        "checked_at": None,
        "stale": True,
        "source": "none",
    }

    if refresh:
        if wanted_provider is None:
            raise errors.validation("choose a provider before refreshing its model list")
        if wanted_provider != config.provider:
            # Probing a provider that is not the saved configuration would need a
            # key we do not have (keys are per provider, but the endpoint must be
            # the saved one to be meaningful).
            raise errors.validation(
                "refresh the list for the configured provider, or save the change first"
            )
        problem = _key_problem(config, store)
        if problem:
            raise errors.ApiError(problem[0], "validation", problem[1], http_status=400)
        models, supported, reason = await _discover_models(config, store)
        entry = ai_models.store(
            config.provider, config.url(),
            models=[{"id": info.id, "name": getattr(info, "name", None)}
                    for info in (models or [])],
            supported=supported, reason=reason)
        payload["source"] = "live"

    if entry is not None:
        payload["discovered"] = [
            {"id": item.get("id"), "name": item.get("name")}
            for item in (entry.get("models") or [])
        ]
        payload["supported"] = entry.get("supported")
        payload["reason"] = entry.get("reason")
        payload["checked_at"] = entry.get("checked_at")
        if payload["source"] != "live":
            payload["source"] = "cache"
    payload["stale"] = ai_models.is_stale(entry)
    return payload


async def _discover_models(config, store) -> tuple[list | None, bool, str | None]:
    """One bounded model listing. Returns ``(models, supported, reason)``.

    Never raises for a provider-side failure: the caller wants to say *why* there
    is no list, not to fail the request.
    """
    try:
        provider = _build(config, store)
    except ProviderError as exc:
        return None, False, exc.message
    try:
        if not getattr(provider, "supports_model_discovery", True):
            return None, False, "this provider has no model-listing endpoint"
        try:
            models = await asyncio.wait_for(provider.list_models(), TEST_TIMEOUT_S)
            return list(models), True, None
        except ProviderError as exc:
            if exc.code == "bad_request":
                return None, False, "this endpoint does not advertise a model list"
            return None, False, exc.message
        except asyncio.TimeoutError:
            return None, False, "the provider did not answer in time"
        except Exception:  # noqa: BLE001 - never echo a body fragment
            return None, False, "the model listing failed"
    finally:
        try:
            await provider.aclose()
        except Exception:  # noqa: BLE001
            pass


@router.get("/ai/conversations", summary="Stored conversations (opt-in)")
async def conversations(limit: int = 50):
    scrub = _scrubber(_load_config(), _keystore())

    def load():
        with ai_backend.open_store() as store:
            if not store.available:
                return {"available": False, "conversations": []}
            ai_backend.register_stored_vins(store)
            # Scrubbed again on the way out: the text may be older than a setting or a
            # key that now has to be hidden.
            return {"available": True, "conversations": [
                {**row, "title": scrub(row["title"])}
                for row in store.ai_list_conversations(limit)]}

    return await asyncio.to_thread(load)


@router.get("/ai/conversations/{conversation_id}", summary="One stored conversation")
async def conversation(request: Request, conversation_id: str):
    config, keys = _load_config(), _keystore()
    scrub, scrub_all = _scrubber(config, keys), _object_scrubber(config, keys)

    # What this run still knows of it is what the next question continues, so that is
    # shown, with any turn that was made while saving was off.
    known = _memory(request).get(conversation_id)

    def load():
        with ai_backend.open_store() as store:
            if not store.available:
                raise errors.ApiError("db_unavailable", "adapter", "no local database found",
                                      http_status=503)
            found = store.ai_get_conversation(conversation_id)
            if found is None:
                raise errors.not_found(f"no conversation {conversation_id}",
                                       code="conversation_not_found")
            ai_backend.register_stored_vins(store)
            return {"conversation": {**found["conversation"],
                                     "title": scrub(found["conversation"]["title"])},
                    "messages": [{**row, "content": scrub(row["content"]),
                                  "meta": scrub_all(row.get("meta")),
                                  "unsaved": bool(row.get("unsaved"))}
                                 for row in (known.messages if known and known.messages
                                             else found["messages"])]}

    return await asyncio.to_thread(load)


@router.delete("/ai/conversations/{conversation_id}", summary="Delete one stored conversation")
async def delete_conversation(request: Request, conversation_id: str):
    memory = _memory(request)
    return await _delete_stored(
        lambda store: store.ai_delete_conversation(conversation_id),
        lambda store: store.ai_get_conversation(conversation_id) is None,
        lambda: memory.forget(conversation_id))


@router.delete("/ai/conversations", summary="Delete all stored conversations")
async def delete_conversations(request: Request):
    return await _delete_stored(lambda store: store.ai_delete_conversations(),
                                lambda store: not store.ai_list_conversations(1),
                                _memory(request).clear)


async def _delete_stored(delete, is_gone, forget) -> dict:
    """Delete from the database, then from memory, then what a turn saved in between.

    In that order a delete that fails takes nothing away from a turn that is running.
    The store never raises, so ``is_gone(store)`` says whether it worked.
    """
    def run():
        store = Store()
        try:
            delete(store)
            return store.available and is_gone(store)
        finally:
            store.close()

    async def gone() -> bool:
        # Also with recording off: forgetting is not recording. Only never create one.
        return not db_path().exists() or await asyncio.to_thread(run)

    if await gone():
        forget()
        if await gone():
            return {"deleted": True}
    raise errors.ApiError("db_unavailable", "adapter", "the database could not be changed; "
                          "the conversations are still there", http_status=503)


# --------------------------------------------------------------------------- #
# one turn: what is asked, what goes with it
# --------------------------------------------------------------------------- #
@dataclass
class _Question:
    """A chat message or a task, as the two routes and the preview receive it."""

    message: str
    task: str | None = None
    tools: bool = False
    conversation_id: str | None = None
    selection: object = None
    session_id: int | None = None
    a: int | None = None
    b: int | None = None
    checks: dict | None = None
    checks_at: str | None = None


def _question(body, task: str | None) -> _Question:
    """The one reading of a request, for sending and for the preview of it."""
    if task and task not in TASKS:
        raise errors.not_found(f"unknown task: {task}", code="unknown_task")
    return _Question(
        message=body.message or ai_prompts.TASK_PROMPTS.get(task or "", ""), task=task or None,
        tools=body.tools, conversation_id=body.conversation_id,
        selection=(getattr(body, "context", None) or {}).get("selection"),
        **{name: getattr(body, name, None)
           for name in ("session_id", "a", "b", "checks", "checks_at")})


@dataclass
class _Turn:
    """Everything decided before a provider is contacted."""

    engine: ChatEngine
    conversation: Conversation
    messages: list[Message]
    question: str
    allow_bus: bool
    evidence: ai_evidence.Evidence | None = None
    verdict: dict | None = None   # also from earlier turns, when no car data may be sent
    show_verdict: bool = False    # news to the user, so shown with this answer
    pack: str | None = None
    ids: tuple = ()
    reset: bool = False      # the conversation asked for is gone; this is a new one
    withheld: bool = False   # earlier turns exist, but may not go to this provider


def _danger(verdict: dict) -> tuple:
    """What tells one danger from another: the reasons, and the read they are from."""
    return verdict.get("session_id"), tuple(
        ai_evidence.without_ages(verdict.get("reasons") or []))


def _may_send_vehicle_data(config) -> bool:
    return config.is_local() or bool(config.send_bus_data_to_remote)


async def _prepare(request: Request, config, store: ai_keys.KeyStore, asked: _Question,
                   provider=None, limiter=None) -> _Turn:
    """Load the conversation, gather the evidence and build the engine for one turn."""
    worker, run = _runner(request)
    allow_bus = _may_send_vehicle_data(config)
    memory = _memory(request)
    known, cleared = memory.get(asked.conversation_id), memory.cleared

    def load():
        with ai_backend.open_store() as db:
            ai_backend.register_stored_vins(db)
            found = known
            # Also when saving is off now: the user reopened one that was saved before.
            if found is None and asked.conversation_id:
                stored = db.ai_get_conversation(asked.conversation_id)
                if stored:
                    found = ConversationMemory.from_stored(asked.conversation_id,
                                                           stored["messages"])
            found = found or Conversation()
            pack = None
            if allow_bus:
                cache = ai_backend.CacheToolBackend(config, worker=worker)
                pack = ai_evidence.gather(
                    cache, db, asked.task, selection=asked.selection, a=asked.a, b=asked.b,
                    session_id=asked.session_id or found.session_id, checks=asked.checks,
                    checks_at=asked.checks_at, earlier=found.verdict)
            return found, pack

    conversation, evidence = await asyncio.to_thread(load)
    if memory.cleared != cleared:
        memory.forget(conversation.id)       # everything was deleted meanwhile
    verdict = evidence.verdict if evidence else conversation.verdict
    # The tool backend is only wired when bus data is allowed; with consent off it is
    # None, so the engine cannot dispatch even if asked. It is pinned to the sessions
    # of the evidence so a tool call cannot widen the scope.
    backend = ai_backend.WebToolBackend(
        worker, config, runner=run,
        sources=evidence.sources) if allow_bus else None
    engine = ChatEngine(provider, config=config, backend=backend, tools_enabled=asked.tools,
                        rate_limiter=limiter, live_reads=config.max_live_reads_per_turn,
                        prior_tokens=conversation.tokens,
                        verdict=verdict, lead=asked.task == "pretrip",
                        flags=evidence.flags if evidence else ())
    question = _scrubber(config, store)(asked.message)
    # Earlier answers may repeat vehicle data, so they need the same permission.
    withheld = conversation.vehicle_data and not allow_bus and bool(conversation.messages)
    history = [] if withheld else conversation.window()
    turn = _Turn(engine=engine, conversation=conversation, question=question, evidence=evidence,
                 messages=[*history, Message(role="user", content=question)],
                 allow_bus=allow_bus, withheld=withheld, verdict=verdict,
                 show_verdict=bool(verdict) and (asked.task == "pretrip" or (
                     verdict["level"] == DO_NOT_DRIVE
                     and conversation.shown != _danger(verdict))),
                 reset=bool(asked.conversation_id) and conversation.id != asked.conversation_id)
    if evidence:
        turn.pack, ids = _render(evidence, config, store, engine.fence.nonce)
        turn.ids = tuple(ids)
    return turn


def _render(evidence, config, store: ai_keys.KeyStore, nonce: str) -> tuple[str, list[str]]:
    keys, vins = store.literals(), bool(config.redact_vin)
    text, ids = ai_prompts.render_evidence(
        evidence.items, nonce=nonce,
        scrubber=lambda value: ai_redact.scrub_obj(value, keys=keys, enabled=vins))
    if evidence.flags:
        text = "SAFETY FLAGS (computed in code; do not change):\n" + "\n".join(
            f"- {flag}" for flag in evidence.flags) + "\n\n" + text
    return text, ids


# --------------------------------------------------------------------------- #
# "what will be sent"
# --------------------------------------------------------------------------- #
@router.get("/ai/what-will-be-sent", summary="Exactly what egresses on the next request")
async def what_will_be_sent(request: Request, message: str = "", task: str | None = None,
                            tools: bool = False, conversation_id: str | None = None,
                            session_id: int | None = None, a: int | None = None,
                            b: int | None = None):
    return await _preview(request, AIPreviewRequest(
        message=message, task=task, tools=tools, conversation_id=conversation_id,
        session_id=session_id, a=a, b=b))


@router.post("/ai/what-will-be-sent",
             summary="The same for a request with check results attached (nothing is sent)")
async def what_will_be_sent_with_checks(request: Request, body: AIPreviewRequest):
    return await _preview(request, body)


async def _preview(request: Request, body: AIPreviewRequest) -> dict:
    config, store = _load_config(), _keystore()
    redact = store.redactor()
    asked = _question(body, body.task)
    problem = None
    try:
        _require_provider(config)
        _require_consent(config, asked)
        _require_key(config, store)
    except errors.ApiError as exc:
        problem = exc.message
    try:
        turn = await _prepare(request, config, store, asked)
    except errors.ApiError as exc:
        # Sending would fail the same way; the rest of the preview is still right.
        problem = problem or exc.message
        turn = await _prepare(request, config, store,
                              _Question(message=asked.message, tools=asked.tools,
                                        conversation_id=asked.conversation_id))
    local = config.is_local()
    return {
        # A provider id is normally a known token, but a key can be pasted into
        # any free-text field; scrub it like the model and URL below.
        "provider": redact(config.provider) if config.provider else config.provider,
        "provider_label": ai_presets.preset_label(config.provider),
        "model": redact(effective_model(config)),
        "base_url": redact(config.url()) if config.url() and not local else None,
        "local": local,
        "redact_vin": config.redact_vin,
        "send_bus_data_to_remote": config.send_bus_data_to_remote,
        "system": ai_prompts.SYSTEM_PROMPT,
        "user": turn.question,
        "messages": [{"role": item.role, "content": item.content}
                     for item in turn.engine.outgoing(turn.messages, turn.pack)],
        "history_messages": len(turn.messages) - 1,
        "history_withheld": turn.withheld,
        "context_pack": turn.pack,
        "context_withheld": not turn.allow_bus,
        "evidence": turn.evidence.scope if turn.evidence else None,
        "tools": ai_tools.tools_json() if turn.engine.tools_enabled else [],
        "problem": problem,
        "note": ("the assistant may also look up stored data while it answers; the results are "
                 "sent too, marked as untrusted vehicle data"
                 if turn.engine.tools_enabled else "nothing else is sent"),
    }


# --------------------------------------------------------------------------- #
# chat + tasks (SSE)
# --------------------------------------------------------------------------- #
@router.post("/ai/chat", summary="Stream an assistant turn (SSE; no write capability)")
async def chat(request: Request, body: AIChatRequest, collect: int = Query(default=0)):
    return await _chat_stream(request, _question(body, body.task), collect=bool(collect))


@router.post("/ai/tasks/{name}", summary="Run a task prompt (SSE)")
async def task(request: Request, name: str, body: AITaskWithChecks,
               collect: int = Query(default=0)):
    return await _chat_stream(request, _question(body, name), collect=bool(collect))


async def _chat_stream(request: Request, asked: _Question, *, collect: bool = False):
    store = _keystore()
    config = _validated_config()
    _require_provider(config)
    _require_consent(config, asked)
    provider = _provider_or_400(config, store)
    # Before the stream starts, so that "no such session" is an ordinary error.
    turn = await _prepare(request, config, store, asked, provider,
                          _rate_limiter(request, config))
    if not _memory(request).is_deleted(turn.conversation):
        _memory(request).keep(turn.conversation)     # so that deleting it reaches this turn
    events = _run_turn(request, config, store, asked, turn)

    if collect:
        collected = [{"event": event, "data": data} async for event, data in events]
        text = "".join(item["data"].get("text", "") for item in collected
                       if item["event"] == "token")
        return JSONResponse({"events": collected, "answer": text,
                             "conversation_id": turn.conversation.id})

    async def sse():
        async with aclosing(events):
            async for event, data in events:
                yield _sse(event, data)

    return StreamingResponse(sse(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    })


async def _run_turn(request: Request, config, store: ai_keys.KeyStore, asked: _Question,
                    turn: _Turn):
    """Yield ``(event, data)`` for one answer; the first is ``meta``, the last ``done``."""
    engine, conversation = turn.engine, turn.conversation
    scrub, scrub_all = _scrubber(config, store), _object_scrubber(config, store)
    evidence = turn.evidence
    cancel = asyncio.Event()
    answer: list[str] = []
    asked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    finished = False
    try:
        yield "meta", {"provider": engine.provider.id, "model": scrub(effective_model(config)),
                       "local": config.is_local(),
                       "context": "included" if turn.pack else "withheld",
                       "tools": engine.tools_enabled,
                       "task": asked.task,
                       "conversation_id": conversation.id,
                       "conversation_reset": turn.reset,
                       "history_messages": len(turn.messages) - 1,
                       "history_withheld": turn.withheld,
                       "evidence": evidence.scope if evidence else None,
                       "verdict": turn.verdict,
                       "show_verdict": turn.show_verdict,
                       "safety_flags": evidence.flags if evidence else [],
                       "key_notice": store.refusal(config.provider, config.url()),
                       "redact_vin": bool(config.redact_vin),
                       "cost_estimate": True}
        stream = engine.stream(
            messages=turn.messages, context_pack=turn.pack, evidence_ids=turn.ids,
            cancel=cancel, max_output_tokens=config.max_output_tokens_per_request)
        # Closed explicitly: a turn that is stopped has to be counted before it is
        # recorded below, not whenever the generator is collected.
        async with aclosing(stream):
            async for event in stream:
                if await request.is_disconnected():
                    cancel.set()
                if event["event"] == "token":
                    answer.append(event["data"]["text"])
                if event["event"] == "done":
                    event["data"]["conversation_id"] = conversation.id
                    # Kept before the client hears that it is done: it may ask again at once.
                    _remember(request, turn, asked, "".join(answer), asked_at, scrub_all,
                              truncated=event["data"]["truncated"],
                              invalid=event["data"].get("invalid_citations"))
                    finished = True
                    await asyncio.to_thread(_record, request, config, engine,
                                            conversation, scrub)
                yield event["event"], event["data"]
    except Exception as exc:  # noqa: BLE001 - never leak a raw traceback
        yield "error", {"code": "internal", "message": scrub(str(exc))[:300],
                        "retry_after_s": None}
        yield "done", {"reason": "error", "finish_reason": "error", "truncated": True,
                       "conversation_id": conversation.id}
    finally:
        if not finished:
            # The user pressed Stop or left. It was still paid for, and a follow-up
            # refers to what was on the screen. Nothing may be awaited here first.
            _remember(request, turn, asked, "".join(answer), asked_at, scrub_all,
                      truncated=True)
            _record(request, config, engine, conversation, scrub)
        await engine.provider.aclose()


def _remember(request: Request, turn: _Turn, asked: _Question, answer: str, asked_at: str,
              scrub_all, *, truncated: bool, invalid: list | None = None) -> None:
    conversation, evidence = turn.conversation, turn.evidence
    if _memory(request).is_deleted(conversation):
        return
    conversation.tokens = turn.engine.meter.conversation_tokens
    conversation.verdict = turn.verdict
    # A failed request is not a turn: the user will ask the same again.
    if turn.engine.answered and answer.strip():
        # What stood beside the answer: reopened without it, an answer that plays a fault
        # down would look like the last word.
        conflict = next((event["data"] for event in turn.engine.conflict(answer)), None)
        scope = evidence.scope if evidence else None
        if scope:
            scope = {**scope, "notes": [note for note in scope["notes"]
                                        if not note.endswith(ai_evidence.AGE_NOTE)]}
        config = turn.engine.config
        conversation.add_turn(
            turn.question, ai_evidence.without_ages(answer), asked_at=asked_at,
            unsaved=not (config.persist_conversations and logging_enabled()),
            meta=scrub_all(ai_evidence.without_ages({
                "verdict": turn.verdict, "show_verdict": turn.show_verdict,
                "safety_flags": list(evidence.flags) if evidence else [],
                "conflict": conflict and {name: conflict[name] for name in ("level", "reasons")},
                "evidence": scope, "withheld": turn.pack is None, "truncated": truncated,
                "invalid_citations": list(invalid or [])})))
        if turn.show_verdict:
            conversation.shown = _danger(turn.verdict)
        conversation.vehicle_data |= turn.pack is not None
        conversation.session_id = asked.session_id or conversation.session_id
    _memory(request).keep(conversation)


def _record(request: Request, config, engine: ChatEngine, conversation: Conversation,
            scrub) -> None:
    """Best-effort usage + opt-in conversation persistence; never raises."""
    usage = engine.meter
    if not usage.total_tokens:
        return
    store = deps.default_store_factory()  # None with --no-log
    if store is None:
        return
    try:
        store.ai_record_usage(engine.provider.id, scrub(effective_model(config)),
                              usage.input_tokens, usage.output_tokens, usage.usd_estimate)
        kept = [item for item in conversation.messages if not item.get("unsaved")]
        memory = _memory(request)
        if config.persist_conversations and kept and not memory.is_deleted(conversation):
            # Hide VINs before cutting: part of one would not be recognised any more.
            title = ai_redact.scrub(scrub(kept[0]["content"]), enabled=True)[:60]
            store.ai_save_conversation(conversation.id, kept, title=title)
            if memory.is_deleted(conversation):      # deleted while it was being saved
                store.ai_delete_conversation(conversation.id)
    except Exception:  # noqa: BLE001
        pass
    finally:
        store.close()
