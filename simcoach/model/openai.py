"""OpenAI Responses-API adapter behind the `Model` seam. The ONLY module that
imports the `openai` SDK (the factory lazy-imports it)."""
import openai

from .base import TokenUsage


def _tools(tools: list[dict]) -> list[dict]:
    """Our {"name","description","input_schema"} specs as Responses function tools.
    strict=False: our schemas are not strict-mode (all-required, no extras) shaped."""
    return [{"type": "function", "name": t["name"], "description": t["description"],
             "parameters": t["input_schema"], "strict": False} for t in tools]


def _effort(tier: str) -> dict:
    """#175 thinking tier -> reasoning effort + output headroom. Reasoning tokens
    share max_output_tokens with the answer, so thinking tiers get real room
    (mirrors ClaudeModel._tier_kw: 16k standard, 32k deep)."""
    if tier == "quick":
        return {"reasoning": {"effort": "none"}}
    if tier == "deep":
        return {"reasoning": {"effort": "xhigh"}, "max_output_tokens": 32000}
    return {"reasoning": {"effort": "medium"}, "max_output_tokens": 16000}


def _get(o, name):
    return o.get(name) if isinstance(o, dict) else getattr(o, name, None)


def _usage_of(resp) -> TokenUsage:
    """Read a Responses `usage` (SDK object or recorded dict) into our neutral shape.
    OpenAI's input_tokens is the TOTAL incl. cached and cache-written tokens; ours
    `input` excludes them (same meaning as the Anthropic mapping). Any field may be
    missing/None. The ONLY place that touches these field names."""
    u = _get(resp, "usage")
    if u is None:
        return TokenUsage()
    d = _get(u, "input_tokens_details")
    total = _get(u, "input_tokens") or 0
    cached = _get(d, "cached_tokens") or 0
    written = _get(d, "cache_write_tokens") or 0
    return TokenUsage(input=max(0, total - cached - written),
                      output=_get(u, "output_tokens") or 0,
                      cache_read=cached, cache_write=written)


class OpenAIModel:
    def __init__(self, model: str, api_key: str, max_tokens: int = 4096):
        self.model = model
        self.max_tokens = max_tokens
        self.client = openai.OpenAI(api_key=api_key)

    def _request(self, system: str, items: list, tools: list[dict], tier: str) -> dict:
        """Stateless Responses kwargs: nothing stored server-side; encrypted reasoning
        comes back so it can be replayed next turn."""
        kw = {"model": self.model, "instructions": system, "input": items,
              "store": False, "include": ["reasoning.encrypted_content"],
              "max_output_tokens": self.max_tokens, **_effort(tier)}
        if tools:
            kw["tools"] = _tools(tools)
        return kw
