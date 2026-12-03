import pytest

from simcoach.model import factory


def test_fake_provider_needs_no_key():
    assert factory.make_model(provider="fake") is not None


def test_anthropic_uses_secrets_when_no_key(monkeypatch):
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": "sk-from-secrets")
    captured = {}
    monkeypatch.setattr(factory, "ClaudeModel",
                        lambda model, api_key: captured.update(model=model, api_key=api_key) or "M")
    m = factory.make_model(provider="anthropic", model="opus")
    assert m == "M"
    assert captured["api_key"] == "sk-from-secrets"
    assert "opus" in captured["model"]  # alias mapped to a claude-opus id


def test_anthropic_no_key_raises(monkeypatch):
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": None)
    with pytest.raises(RuntimeError, match="API key"):
        factory.make_model(provider="anthropic")


def test_lazy_model_defers_construction(monkeypatch):
    # No key: constructing LazyModel must NOT raise; only calling it does.
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": None)
    lm = factory.LazyModel()  # no raise
    with pytest.raises(RuntimeError, match="API key"):
        lm.complete("sys", [{"role": "user", "content": "hi"}])


def test_anthropic_explicit_api_key_wins(monkeypatch):
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": "sk-from-secrets")
    captured = {}
    monkeypatch.setattr(factory, "ClaudeModel",
                        lambda model, api_key: captured.update(model=model, api_key=api_key) or "M")
    m = factory.make_model(provider="anthropic", api_key="sk-explicit")
    assert m == "M"
    assert captured["api_key"] == "sk-explicit"


def test_lazy_model_run_stream_defers_construction(monkeypatch):
    # No key: constructing LazyModel must NOT raise; only iterating run_stream does.
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": None)
    lm = factory.LazyModel()  # no raise
    with pytest.raises(RuntimeError, match="API key"):
        list(lm.run_stream("sys", [{"role": "user", "content": "hi"}], [], lambda n, i: ""))


def _cfg(monkeypatch, **over):
    from simcoach import config
    base = dict(config.DEFAULTS, **over)
    monkeypatch.setattr(config, "load_config", lambda *a, **k: base)
    return base


def test_lazy_model_builds_once(monkeypatch):
    calls = {"n": 0}
    def fake_make(provider, model):
        calls["n"] += 1
        class M:
            def complete(self, s, m): return "ok"
            def run(self, s, m, t, d): return "ok"
        return M()
    monkeypatch.setattr(factory, "make_model", fake_make)
    _cfg(monkeypatch, provider="fake")
    lm = factory.LazyModel()
    assert lm.complete("s", []) == "ok"
    assert lm.complete("s", []) == "ok"
    assert calls["n"] == 1  # built once, cached


def test_resolve_tiers_and_legacy_aliases():
    assert factory.resolve("openai", "sonnet") == "gpt-6.2-sol"
    assert factory.resolve("anthropic", "deep") == "claude-opus-5"
    assert factory.resolve("anthropic", "haiku") == "claude-haiku-4-5-20251001"
    assert factory.resolve("openai", "cheapest") == "gpt-6-luna"
    assert factory.resolve("openai", "gpt-custom") == "gpt-custom"


def test_make_model_openai_requires_openai_key(monkeypatch):
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": None)
    with pytest.raises(factory.CoachUserError) as e:
        factory.make_model(provider="openai")
    assert str(e.value) == "No OpenAI API key set — add one in Settings."


def test_make_model_openai_builds_with_resolved_id(monkeypatch):
    import sys
    import types
    seen = {}
    mod = types.ModuleType("simcoach.model.openai")
    mod.OpenAIModel = lambda model, api_key: seen.update(model=model, key=api_key) or "O"
    monkeypatch.setitem(sys.modules, "simcoach.model.openai", mod)
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": f"k-{provider}")
    assert factory.make_model(provider="openai", model="deep") == "O"
    assert seen == {"model": "gpt-6.2-astra", "key": "k-openai"}


def test_lazy_model_rebuilds_on_config_change(monkeypatch):
    built = []
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": "k")
    monkeypatch.setattr(factory, "make_model",
                        lambda provider=None, model=None, api_key=None:
                        built.append(provider) or object())
    cfg = _cfg(monkeypatch, provider="anthropic")
    lm = factory.LazyModel()
    first = lm._get()
    assert lm._get() is first
    cfg["provider"] = "openai"
    second = lm._get()
    assert second is not first and built == ["anthropic", "openai"]


def test_unknown_provider_in_config_falls_back_to_anthropic(monkeypatch):
    _cfg(monkeypatch, provider="bogus")
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": None)
    with pytest.raises(factory.CoachUserError, match="Anthropic"):
        factory.make_model()


def test_lazy_model_rebuilds_on_key_and_model_change(monkeypatch):
    built = []
    key = {"v": "k1"}
    monkeypatch.setattr(factory, "get_api_key", lambda provider="anthropic": key["v"])
    monkeypatch.setattr(factory, "make_model",
                        lambda provider=None, model=None, api_key=None:
                        built.append((model, factory.get_api_key())) or object())
    cfg = _cfg(monkeypatch, provider="openai", model="balanced")
    lm = factory.LazyModel()
    first = lm._get()
    assert lm._get() is first
    key["v"] = "k2"                      # Save key -> next question uses it
    second = lm._get()
    assert second is not first and lm._get() is second
    cfg["model"] = "deep"
    third = lm._get()
    assert third is not second and len(built) == 3
    assert built[1][1] == "k2" and built[0][1] == "k1" and built[2][0] != built[1][0]
