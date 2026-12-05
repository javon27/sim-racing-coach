import copy
import json
import pathlib

import openai
import pytest
from openai._models import construct_type
from openai.types.responses import Response, ResponseStreamEvent

from simcoach.model.base import CHAT_ID, CoachUserError, TokenUsage
from simcoach.model.claude import MAX_TOOL_ITERATIONS
from simcoach.model.openai import OpenAIModel, _effort, _tools, _usage_of

try:            # the SDK's own HTTP library: httpx2 on newer SDKs, httpx before
    import httpx2 as httpx
except ImportError:
    import httpx

FIX = pathlib.Path(__file__).parent / "fixtures" / "openai"


def _final(name, *path):
    d = json.loads((FIX / name).read_text(encoding="utf-8"))
    for p in path:
        d = d[p]
    return d["final"]


def test_tools_convert_non_strict():
    src = [{"name": "a", "description": "d", "input_schema": {"type": "object", "properties": {}}}]
    out = _tools(src)
    assert out == [{"type": "function", "name": "a", "description": "d",
                    "parameters": src[0]["input_schema"], "strict": False}]


def test_effort_tiers():
    assert _effort("quick", "gpt-6-luna")["reasoning"] == {"effort": "none"}
    assert _effort("standard", "gpt-6-luna")["reasoning"] == {"effort": "medium"}
    assert _effort("standard", "gpt-6-luna")["max_output_tokens"] >= 16000
    assert _effort("deep", "gpt-6-luna")["reasoning"] == {"effort": "xhigh"}
    assert _effort("deep", "gpt-6-luna")["max_output_tokens"] >= 32000


# Pinned from the live 400 (2026-12-02): gpt-6.2-astra / gpt-6.2-sol reject effort
# "none" (and "minimal") with unsupported_value; "low" is accepted by every reasoning
# model. Only the ids confirmed to take "none" get it; unknown/custom ids get "low".
@pytest.mark.parametrize("model, lowest", [
    ("gpt-6.2-sol", "low"), ("gpt-6.2-astra", "low"),
    ("gpt-6.1-terra", "none"), ("gpt-6-luna", "none"), ("my-custom-model", "low"),
])
def test_lowest_effort_is_model_aware(model, lowest):
    assert _effort("quick", model)["reasoning"] == {"effort": lowest}
    assert _effort("standard", model)["reasoning"] == {"effort": "medium"}
    assert _effort("deep", model)["reasoning"] == {"effort": "xhigh"}
    final = _load("classify.json")["final"]
    m = OpenAIModel(model=model, api_key="k")
    m.client = _Fake([final])
    m.complete("SYS", [{"role": "user", "content": "q"}])
    m.classify("q", {}, timeout=1.0)
    m.client.turns = [_text_turn()]
    _run(m, thinking="quick")
    assert [c["reasoning"] for c in m.client.calls] == [{"effort": lowest}] * 3


def test_usage_from_recorded_fixture():
    resp = _final("stream_text.json")
    u = _usage_of(resp)
    assert u.input + u.cache_read + u.cache_write == resp["usage"]["input_tokens"]
    assert u.output == resp["usage"]["output_tokens"]


def test_usage_cache_probe_pins_the_split():
    cold = _usage_of(_final("cache_probe.json", "first"))
    assert cold.cache_write > 0 and cold.cache_read == 0
    warm = _usage_of(_final("cache_probe.json", "second"))
    assert warm.cache_read > 0 and warm.cache_write == 0


def test_usage_accepts_sdk_object_and_missing_fields():
    from types import SimpleNamespace as NS
    r = NS(usage=NS(input_tokens=100, output_tokens=5,
                    input_tokens_details=NS(cached_tokens=60, cache_write_tokens=None)))
    u = _usage_of(r)
    assert (u.input, u.output, u.cache_read, u.cache_write) == (40, 5, 60, 0)
    assert _usage_of(NS(usage=None)).total == 0
    assert _usage_of({}).total == 0


def test_request_is_stateless():
    m = OpenAIModel(model="gpt-x", api_key="k")
    kw = m._request("SYS", [{"role": "user", "content": "hi"}], [], "standard")
    assert kw["store"] is False
    assert kw["include"] == ["reasoning.encrypted_content"]
    assert "instructions" not in kw
    assert kw["model"] == "gpt-x"
    assert kw["input"] == [_SYS_ITEM, {"role": "user", "content": "hi"}]


# Pinned live 2026-12-02: gpt-6.2-sol/-astra never cache a system prompt sent as
# `instructions` (write 0 / read 0 on identical calls); sent as the first input item
# -- a developer message with an explicit breakpoint -- all four catalog models write
# it on call 1 and read it on call 2.
_SYS_ITEM = {"role": "developer", "content": [
    {"type": "input_text", "text": "SYS", "prompt_cache_breakpoint": {"mode": "explicit"}}]}


def test_system_prompt_is_first_input_item_with_breakpoint():
    m = OpenAIModel(model="gpt-6.2-sol", api_key="k")
    kw = m._request("SYS", [{"role": "user", "content": "hi"}], [], "quick")
    assert kw["input"][0] == _SYS_ITEM
    assert "instructions" not in kw
    assert m._request("", [], [], "quick")["input"] == []     # no empty text block


# ---- Task 3: streaming tool loop, complete, classify, errors --------------------
# A fake client replays the recorded fixtures as real SDK event objects (built with
# the SDK's own construct_type), so the adapter is exercised against the exact types
# `responses.create(stream=True)` yields. No network.
TOOLS = [{"name": "get_session_status", "description": "d",
          "input_schema": {"type": "object", "properties": {}}}]
TOOL_OUT = "Session: Spa, Toyota GR010, lap 7, dry, 24C track."


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def _events(call):
    return [construct_type(type_=ResponseStreamEvent, value=e) for e in call["events"]]


class _Stream(list):
    """The SDK Stream's surface the adapter uses: iterable + context manager."""
    closed = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.closed = True


class _Fake:
    """`responses.create` replays one scripted turn per call (a list of event dicts,
    or a Response dict when not streaming, or an exception to raise) and snapshots
    each request's kwargs at call time."""

    def __init__(self, turns):
        self.responses = self
        self.turns = list(turns)
        self.calls = []
        self.options = None

    def with_options(self, **kw):
        self.options = kw
        return self

    def create(self, **kw):
        self.calls.append(copy.deepcopy(kw))
        t = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        if isinstance(t, Exception):
            raise t
        if kw.get("stream"):
            return _Stream(construct_type(type_=ResponseStreamEvent, value=e) for e in t)
        return construct_type(type_=Response, value=t)


def _model(turns):
    m = OpenAIModel(model="gpt-x", api_key="k")
    m.client = _Fake(turns)
    return m


def _run(m, tools=TOOLS, dispatch=lambda n, i: TOOL_OUT, **kw):
    msgs = [{"role": "user", "content": "q"}]
    return list(m.run_stream("SYS", msgs, tools, dispatch, **kw))


def _tool_turn():
    return _load("stream_tool_call.json")["turn1"]["events"]


def _text_turn():
    return _load("stream_text.json")["events"]


def test_stream_text_events():
    d = _load("stream_text.json")
    evs = _run(_model([d["events"]]))
    text = "".join(e["text"] for e in evs if e["type"] == "text")
    assert text == d["final"]["output"][0]["content"][0]["text"]
    usage = [e for e in evs if e["type"] == "usage"]
    assert len(usage) == 1 and usage[0]["model"] == "gpt-x"
    assert usage[0]["usage"]["output"] == d["final"]["usage"]["output_tokens"]
    assert not [e for e in evs if e["type"] == "stop"]


def test_tool_turn_replays_reasoning_and_call():
    d = _load("stream_tool_call_reasoning.json")
    m = _model([d["turn1"]["events"], d["turn2"]["events"]])
    evs = _run(m)
    assert [e["type"] for e in evs][:3] == ["thinking", "usage", "tool"]
    second = m.client.calls[1]["input"]
    # exactly what the live API accepted on turn 2 (stripped items, original order)
    assert second[0] == _SYS_ITEM and second[1] == {"role": "user", "content": "q"}
    assert second[2:] == d["turn2"]["request"]["input"][1:]
    assert [i["type"] for i in second[-3:]] == ["reasoning", "function_call",
                                               "function_call_output"]
    assert second[-3]["encrypted_content"]
    assert second[-1]["call_id"] == second[-2]["call_id"]
    assert sum(e["type"] == "usage" for e in evs) == 2


def test_dispatch_error_becomes_tool_output():
    def boom(n, i):
        raise ValueError("no lap")
    m = _model([_tool_turn(), _text_turn()])
    _run(m, dispatch=boom)
    assert m.client.calls[1]["input"][-1]["output"] == "error: ValueError: no lap"


def test_bad_tool_arguments_become_tool_output():
    turn = copy.deepcopy(_tool_turn())
    turn[-1]["response"]["output"][0]["arguments"] = "{not json"
    seen = []
    m = _model([turn, _text_turn()])
    _run(m, dispatch=lambda n, i: seen.append(i) or "")
    assert seen == []
    assert m.client.calls[1]["input"][-1]["output"].startswith("error: ")


def test_iteration_cap_makes_tool_free_call():
    m = _model([_tool_turn()] * MAX_TOOL_ITERATIONS + [_text_turn()])
    evs = _run(m)
    calls = m.client.calls
    assert len(calls) == MAX_TOOL_ITERATIONS + 1
    assert calls[-1]["tool_choice"] == "none"
    assert calls[-1]["tools"] == calls[0]["tools"]
    assert sum(e["type"] == "tool" for e in evs) == MAX_TOOL_ITERATIONS
    assert sum(e["type"] == "usage" for e in evs) == MAX_TOOL_ITERATIONS + 1


def test_force_tool_first_turn_only():
    m = _model([_tool_turn(), _text_turn()])
    _run(m, force_tool=True)
    assert m.client.calls[0]["tool_choice"] == "required"
    assert "tool_choice" not in m.client.calls[1]
    m = _model([_text_turn()])
    _run(m)
    assert "tool_choice" not in m.client.calls[0]


def test_no_tools_sends_no_tool_choice():
    m = _model([_text_turn()])
    _run(m, tools=[], force_tool=True)
    assert "tools" not in m.client.calls[0] and "tool_choice" not in m.client.calls[0]


def _incomplete(reason):
    """SYNTHETIC (only for reasons never recorded live, e.g. content_filter):
    stream_text's events with the terminal event swapped for a `response.incomplete`
    carrying `reason`. max_output_tokens is pinned by stream_incomplete.json."""
    evs = copy.deepcopy(_text_turn())
    resp = evs[-1]["response"]
    resp.update(status="incomplete", incomplete_details={"reason": reason})
    evs[-1] = {"type": "response.incomplete", "response": resp,
               "sequence_number": evs[-1]["sequence_number"]}
    return evs


def test_max_output_tokens_yields_stop():
    rec = _load("stream_incomplete.json")     # REAL capped call (max_output_tokens=16)
    assert rec["final"]["incomplete_details"] == {"reason": "max_output_tokens"}
    evs = _run(_model([rec["events"]]))
    assert evs[-1] == {"type": "stop", "reason": "max_tokens"}
    assert sum(e["type"] == "usage" for e in evs) == 1
    evs = _run(_model([_incomplete("content_filter")]))
    assert not [e for e in evs if e["type"] == "stop"]


def test_prefix_is_byte_stable_across_turns():
    m = _model([_tool_turn()] * MAX_TOOL_ITERATIONS + [_text_turn()])
    _run(m)
    calls = m.client.calls
    assert len(calls) == MAX_TOOL_ITERATIONS + 1     # 8 tool turns + the cap call
    assert all("instructions" not in c for c in calls)
    head = {json.dumps(c["input"][0]) for c in calls}
    tools = {json.dumps(c["tools"], sort_keys=False) for c in calls}
    assert head == {json.dumps(_SYS_ITEM)} and len(tools) == 1


def test_cache_key_is_chat_id():
    tok = CHAT_ID.set("c1")
    try:
        m = _model([_tool_turn(), _text_turn()])
        _run(m)
        assert [c.get("prompt_cache_key") for c in m.client.calls] == ["c1", "c1"]
    finally:
        CHAT_ID.reset(tok)
    m = _model([_tool_turn(), _text_turn()])
    _run(m)
    assert all("prompt_cache_key" not in c for c in m.client.calls)


def test_cached_tokens_map_to_cache_read():
    evs = _run(_model([_load("cache_probe.json")["second"]["events"], _text_turn()]))
    assert next(e for e in evs if e["type"] == "usage")["usage"]["cache_read"] > 0


def test_history_from_a_claude_chat_does_not_crash():
    """SYNTHETIC: an assistant turn carrying Anthropic-style blocks keeps its text
    only; a tool_result-only turn is dropped."""
    m = _model([_text_turn()])
    msgs = [{"role": "user", "content": "q1"},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "hmm", "signature": "s"},
                {"type": "text", "text": "a1"},
                {"type": "tool_use", "id": "t", "name": "x", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                          "content": "r"}]},
            {"role": "user", "content": "q2"}]
    list(m.run_stream("SYS", msgs, TOOLS, lambda n, i: ""))
    assert m.client.calls[0]["input"] == [_SYS_ITEM,
        {"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"}]


def test_classify_returns_object_and_usage():
    d = _load("classify.json")
    m = _model([d["final"]])
    obj, usage = m.classify("why slow in T3?", {"type": "object"}, timeout=1.5)
    assert obj == {"kind": "driving"}
    assert usage.output == d["final"]["usage"]["output_tokens"]
    assert m.client.options == {"timeout": 1.5, "max_retries": 0}
    kw = m.client.calls[0]
    assert kw["reasoning"] == {"effort": "low"} and kw["max_output_tokens"] == 256
    assert "json" in kw["instructions"].lower() and "text" not in kw


def test_classify_never_raises():
    m = _model([openai.APITimeoutError(request=httpx.Request("POST", "https://x"))])
    assert m.classify("q", {}, timeout=0.1) == (None, TokenUsage())


def test_complete_returns_text():
    m = _model([_load("classify.json")["final"]])
    assert m.complete("SYS", [{"role": "user", "content": "q"}]) == '{"kind":"driving"}'
    assert m.client.calls[0]["reasoning"] == {"effort": "low"}     # gpt-x: unknown id


_REQ = httpx.Request("POST", "https://api.openai.com/v1/responses")


def _status_error(status, code=None):
    body = {"error": {"message": "boom sk-SECRET", "type": "x", "code": code}}
    return openai.OpenAI(api_key="x")._make_status_error(
        "boom sk-SECRET", body=body, response=httpx.Response(status, request=_REQ))


@pytest.mark.parametrize("exc, needle", [
    (_status_error(401, "invalid_api_key"), "rejected the API key"),
    (_status_error(429, "insufficient_quota"), "out of credit"),
    (_status_error(429, "rate_limit_exceeded"), "rate limit"),
    (_status_error(404, "model_not_found"), "doesn't recognize the coach's model"),
    (_status_error(500), "having trouble"),
    (_status_error(503), "having trouble"),
    (openai.APIConnectionError(request=_REQ), "Can't reach OpenAI"),
    (openai.APITimeoutError(request=_REQ), "Can't reach OpenAI"),
    # SYNTHETIC: a mid-stream error the SDK raises bare (no HTTP status)
    (openai.APIError("x", _REQ, body={"code": "insufficient_quota"}), "out of credit"),
])
def test_api_errors_map_to_user_messages(exc, needle):
    with pytest.raises(CoachUserError, match=needle) as ei:
        _run(_model([exc]))
    assert "OpenAI" in str(ei.value) and "SECRET" not in str(ei.value)
    assert ei.value.__cause__ is None  # the SDK chain can carry a key into the log
    with pytest.raises(CoachUserError, match=needle):
        _model([exc]).complete("SYS", [{"role": "user", "content": "q"}])


def test_insufficient_quota_points_at_billing():
    with pytest.raises(CoachUserError, match="billing") as ei:
        _run(_model([_status_error(429, "insufficient_quota")]))
    assert "credit" in str(ei.value)


def test_other_api_error_stays_masked():
    with pytest.raises(openai.BadRequestError):
        _run(_model([_status_error(400, "invalid_value")]))


@pytest.mark.parametrize("terminal, needle", [
    # SYNTHETIC: never observed live
    ({"type": "error", "code": "insufficient_quota", "message": "m", "sequence_number": 9},
     "out of credit"),
    ({"type": "error", "code": "weird", "message": "m", "sequence_number": 9},
     "having trouble"),
    ({"type": "response.failed", "sequence_number": 9,
      "response": {**_load("stream_text.json")["final"], "status": "failed",
                   "error": {"code": "server_error", "message": "m"}}},
     "having trouble"),
    ({"type": "response.failed", "sequence_number": 9,
      "response": {**_load("stream_text.json")["final"], "status": "failed",
                   "error": {"code": "rate_limit_exceeded", "message": "m"}}},
     "rate limit"),
])
def test_mid_stream_error_events_raise(terminal, needle):
    evs = _text_turn()[:5] + [terminal]
    with pytest.raises(CoachUserError, match=needle):
        _run(_model([evs]))


def test_stream_without_terminal_event_raises():
    with pytest.raises(RuntimeError, match="ended without"):
        _run(_model([_text_turn()[:5]]))


def test_run_sums_usage_and_text():
    m = _model([_tool_turn(), _text_turn()])
    res = m.run("SYS", [{"role": "user", "content": "q"}], TOOLS, lambda n, i: TOOL_OUT)
    assert res.text and res.usage.output > 0
    assert m.can_force_tool is True


def test_raised_user_error_carries_no_key_chain(caplog):
    # h11's "Illegal header value b'Bearer <key>'" rides the SDK's exception chain; a masked
    # key rides a 401's message. Neither may reach a traceback or the log.
    key = "sk-proj-SECRETKEYBODY0123456789"
    inner = ValueError(f"Illegal header value b'Bearer {key}'")
    conn = openai.APIConnectionError(request=_REQ)
    conn.__cause__ = inner
    masked = _status_error(401, "invalid_api_key")
    masked.message = "Incorrect API key provided: sk-proj-****abcd"
    for exc in (conn, masked):
        with caplog.at_level("DEBUG"), pytest.raises(CoachUserError) as ei:
            _run(_model([exc]))
        assert ei.value.__cause__ is None and ei.value.__context__ is None
        assert key not in str(ei.value)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert key not in logged and "sk-proj-****abcd" not in logged
    assert "status=401" in logged


def test_deeply_nested_tool_arguments_become_tool_output():
    turn = copy.deepcopy(_tool_turn())
    turn[-1]["response"]["output"][0]["arguments"] = "[" * 100000
    seen = []
    m = _model([turn, _text_turn()])
    _run(m, dispatch=lambda n, i: seen.append(i) or "")
    assert seen == []
    assert m.client.calls[1]["input"][-1]["output"].startswith("error: ")
