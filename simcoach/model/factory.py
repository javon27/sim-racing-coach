from __future__ import annotations

import functools
import threading

from ..secrets import get_api_key
from .base import CoachUserError, Model
from .claude import ClaudeModel

SUPPORTED = ("anthropic", "openai", "fake")   # implemented now
PLANNED = ("gemini", "local")                 # extension points

# Tier -> model id per provider. Settings name the ROLE (and "cheapest" is the
# coach.classifier_model default, #175), so no model id lives outside this package.
TIERS: dict[str, dict[str, str]] = {
    "anthropic": {
        "deep": "claude-opus-5",
        "balanced": "claude-sonnet-5",
        "fast": "claude-haiku-4-5-20251001",
        "cheapest": "claude-haiku-4-5-20251001",
    },
    "openai": {
        "deep": "gpt-6.2-astra",
        "balanced": "gpt-6.2-sol",
        "fast": "gpt-6.1-terra",
        "cheapest": "gpt-6-luna",
    },
}
_LEGACY = {"opus": "deep", "sonnet": "balanced", "haiku": "fast"}
_NO_KEY = {
    "anthropic": "No Anthropic API key set — add one in Settings.",
    "openai": "No OpenAI API key set — add one in Settings.",
}


def resolve(provider: str, name: str) -> str:
    """Tier name or legacy alias -> that provider's model id; a raw id passes through."""
    tiers = TIERS[provider]
    return tiers.get(_LEGACY.get(name, name), name)


def _config_provider() -> str:
    # A hand-edited config may hold anything: fall back rather than raise.
    from .. import config
    p = str(config.load_config().get("provider") or "").lower()
    return p if p in SUPPORTED else "anthropic"


def _key_or_raise(provider: str, api_key: str | None = None) -> str:
    key = api_key or get_api_key(provider)
    if not key:
        raise CoachUserError(_NO_KEY[provider])
    return key


def _build(provider: str, model_id: str, key: str) -> Model:
    if provider == "openai":
        from .openai import OpenAIModel  # lazy + relative: never import the SDK at module top
        return OpenAIModel(model=model_id, api_key=key)
    return ClaudeModel(model=model_id, api_key=key)


def make_model(provider: str | None = None, model: str | None = None,
               api_key: str | None = None) -> Model:
    """Return a Model for the given provider (default: config["provider"])."""
    provider = (provider or _config_provider()).lower()
    if provider == "fake":
        from .fake import FakeModel
        return FakeModel()
    if provider in TIERS:
        key = _key_or_raise(provider, api_key)
        if model is None:
            from .. import config
            model = config.load_config()["model"]
        return _build(provider, resolve(provider, model), key)
    if provider in PLANNED:
        raise NotImplementedError(
            f"{provider} provider not implemented yet — add simcoach/model/{provider}.py "
            f"implementing the Model protocol (import its SDK only there) and register it in make_model.")
    raise ValueError(f"unknown model provider {provider!r}; supported={SUPPORTED}, planned={PLANNED}")


def make_classifier(name: str | None, provider: str | None = None) -> Model | None:
    """#175: the Model behind the thinking router's classify() call, or None when the
    setting is "none" (keyword rules only). `name` is coach.classifier_model: a tier
    or a model id. Raises like make_model (no key) -- the router treats that as
    a failed call and falls back to the rules."""
    if not name or name == "none":
        return None
    provider = (provider or _config_provider()).lower()
    if provider == "fake":
        from .fake import FakeModel
        return FakeModel()
    if provider not in TIERS:
        return make_model(provider=provider, model=name)
    return _cached_classifier(provider, resolve(provider, name), _key_or_raise(provider))


@functools.lru_cache(maxsize=4)
def _cached_classifier(provider: str, model_id: str, key: str) -> Model:
    # One client per (provider, model, key), so questions asked in quick succession reuse a
    # warm connection. Only that: the SDK pool drops an idle connection after 5 s
    # (httpx2 keepalive_expiry), so a garage question minutes after the last one
    # still pays a fresh TLS handshake inside the router's budget (#183: 1.5 s, see
    # thinking.CLASSIFY_TIMEOUT_S).
    return _build(provider, model_id, key)


class LazyModel:
    """Model that defers make_model() until first use, so a server can boot with
    no API key set and only fail when the coach is actually called."""
    def __init__(self):
        self._sig, self._impl = None, None
        self._lock = threading.Lock()

    def _get(self):
        # FastAPI runs sync handlers in a threadpool, so concurrent calls could
        # race to double-build. Read config + key each call (cheap), rebuild only
        # under the lock when (provider, model, key) changed -- a Settings switch
        # takes effect on the next call with no restart.
        from .. import config
        provider = _config_provider()
        model = config.load_config()["model"]
        key = None if provider == "fake" else get_api_key(provider)
        sig = (provider, resolve(provider, model) if provider in TIERS else model, key)
        if self._impl is None or sig != self._sig:
            with self._lock:
                if self._impl is None or sig != self._sig:
                    self._impl = make_model(provider=provider, model=model)
                    self._sig = sig
        return self._impl

    def complete(self, system, messages):
        return self._get().complete(system, messages)

    def run(self, system, messages, tools, dispatch):
        return self._get().run(system, messages, tools, dispatch)

    @property
    def can_force_tool(self):
        return getattr(self._get(), "can_force_tool", True)

    def run_stream(self, system, messages, tools, dispatch, force_tool=False,
                   thinking="standard"):
        # Must be a generator (has `yield`) so `self._get()` runs on first
        # iteration, not at call time — a no-key RuntimeError then surfaces
        # lazily, inside the caller's try/except around the iteration.
        yield from self._get().run_stream(system, messages, tools, dispatch,
                                          force_tool=force_tool, thinking=thinking)
