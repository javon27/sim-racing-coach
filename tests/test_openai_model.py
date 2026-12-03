import json
import pathlib

from simcoach.model.openai import OpenAIModel, _effort, _tools, _usage_of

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
    assert _effort("quick")["reasoning"] == {"effort": "none"}
    assert _effort("standard")["reasoning"] == {"effort": "medium"}
    assert _effort("standard")["max_output_tokens"] >= 16000
    assert _effort("deep")["reasoning"] == {"effort": "xhigh"}
    assert _effort("deep")["max_output_tokens"] >= 32000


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
    assert kw["instructions"] == "SYS"
    assert kw["model"] == "gpt-x"
    assert kw["input"] == [{"role": "user", "content": "hi"}]
