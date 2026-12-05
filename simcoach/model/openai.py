"""OpenAI Responses-API adapter behind the `Model` seam. The ONLY module that
imports the `openai` SDK (the factory lazy-imports it)."""
import json
import logging
from collections.abc import Callable, Iterator

import openai

from .base import CHAT_ID, TURN_TAG, CoachUserError, RunResult, TokenUsage, _json_object
from .claude import MAX_TOOL_ITERATIONS

_log = logging.getLogger(__name__)


def _tools(tools: list[dict]) -> list[dict]:
    """Our {"name","description","input_schema"} specs as Responses function tools.
    strict=False: our schemas are not strict-mode (all-required, no extras) shaped."""
    return [{"type": "function", "name": t["name"], "description": t["description"],
             "parameters": t["input_schema"], "strict": False} for t in tools]


# Models confirmed live to accept reasoning effort "none". gpt-6.2-astra/-sol 400 on
# "none" and "minimal" (unsupported_value, 2026-12-02); "low" is what every reasoning
# model accepts, so any other id (unknown/custom included) gets "low".
_TAKES_NONE = frozenset({"gpt-6.1-terra", "gpt-6-luna"})


def _lowest(model: str) -> str:
    return "none" if model in _TAKES_NONE else "low"


def _effort(tier: str, model: str, max_tokens: int = 0) -> dict:
    """#175 thinking tier -> reasoning effort + output headroom. Reasoning tokens
    share max_output_tokens with the answer, so thinking tiers get real room
    (mirrors ClaudeModel._tier_kw: 16k standard, 32k deep)."""
    if tier == "quick":
        return {"reasoning": {"effort": _lowest(model)}}
    if tier == "deep":
        return {"reasoning": {"effort": "xhigh"}, "max_output_tokens": max(max_tokens, 32000)}
    return {"reasoning": {"effort": "medium"}, "max_output_tokens": max(max_tokens, 16000)}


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


def _input(messages: list[dict]) -> list[dict]:
    """Our role/content history as Responses `input` items. String content passes
    through as-is (all the coach ever stores). Block-list content -- an Anthropic
    turn with thinking/tool_use/tool_result blocks -- keeps only its text blocks, and
    a turn left with no text is dropped, so a chat begun on Claude continues here."""
    out = []
    for m in messages:
        c = m.get("content")
        if not isinstance(c, str):
            c = "".join(_get(b, "text") or "" for b in c or [] if _get(b, "type") == "text")
        if c:
            out.append({"role": m["role"], "content": c})
    return out


def _replay(item) -> dict:
    """An output item as a next-turn input item. The SDK dump carries None-valued
    extras (async_, caller, namespace) and parsed_arguments the API 400s on
    (scripts/record_openai_fixtures.py), so they are stripped."""
    d = item.model_dump(mode="json")
    return {k: v for k, v in d.items() if v is not None and k != "parsed_arguments"}


class OpenAIModel:
    can_force_tool = True    # tool_choice="required" confirmed live (fixture recording)

    def __init__(self, model: str, api_key: str, max_tokens: int = 4096):
        self.model = model
        self.max_tokens = max_tokens
        self.client = openai.OpenAI(api_key=api_key)

    def _request(self, system: str, items: list, tools: list[dict], tier: str) -> dict:
        """Stateless Responses kwargs: nothing stored server-side; encrypted reasoning
        comes back so it can be replayed next turn. The system prompt rides as the
        FIRST input item -- a developer message with an explicit cache breakpoint --
        not in `instructions`: gpt-6.2-sol/-astra never cache an `instructions`
        prompt (live 2026-12-02: write 0 / read 0 on identical calls, with or without
        prompt_cache_options); as a breakpointed developer item every catalog model
        writes then reads it."""
        head = [{"role": "developer", "content": [
            {"type": "input_text", "text": system,
             "prompt_cache_breakpoint": {"mode": "explicit"}}]}] if system else []
        kw = {"model": self.model, "input": head + items,
              "store": False, "include": ["reasoning.encrypted_content"],
              "max_output_tokens": self.max_tokens, **_effort(tier, self.model, self.max_tokens)}
        if tools:
            kw["tools"] = _tools(tools)
        return kw

    def complete(self, system: str, messages: list[dict]) -> str:
        """One plain, non-streamed answer at the quick tier (lowest effort)."""
        try:
            resp = self.client.responses.create(
                **self._request(system, _input(messages), [], "quick"))
        except openai.APIError as e:
            msg = _api_error_message(e)
            if msg is None:
                raise
            # Raised AFTER the except block (no __cause__/__context__): the SDK chain can
            # carry request headers (a key) into server.log.
            _log.warning("API error: %s status=%s code=%s", type(e).__name__,
                         getattr(e, "status_code", None), getattr(e, "code", None))
            err = CoachUserError(msg)
        else:
            return resp.output_text
        raise err

    def classify(self, prompt: str, schema: dict, *,
                 timeout: float) -> tuple[dict | None, TokenUsage]:
        """#175 router call, as ClaudeModel.classify: JSON asked for in words, SDK
        timeout `timeout` s, no retries, lowest reasoning effort. Never raises."""
        try:
            resp = self.client.with_options(timeout=timeout, max_retries=0).responses.create(
                model=self.model, store=False, max_output_tokens=256,
                reasoning={"effort": _lowest(self.model)},
                instructions=("Reply with ONLY one JSON object matching this JSON schema, "
                              "no prose: " + json.dumps(schema)),
                input=prompt)
        except Exception as e:
            # never the message: an OpenAI 401 body echoes a (masked) key
            _log.info("classifier call failed: %s status=%s code=%s", type(e).__name__,
                      getattr(e, "status_code", None), getattr(e, "code", None))
            return None, TokenUsage()
        return _json_object(resp.output_text or ""), _usage_of(resp)

    def _stream_turn(self, kw: dict, thinking: str):
        """One streamed model turn: yields `text` per delta, `thinking` when a
        reasoning item starts, then this turn's one `usage` event; returns the
        final Response (completed or incomplete). Every billed loop call goes
        through here."""
        final = None
        # `with`: an error event or an abandoned generator still closes the connection.
        with self.client.responses.create(stream=True, **kw) as stream:
            for ev in stream:
                kind = ev.type
                if kind == "response.output_text.delta":
                    yield {"type": "text", "text": ev.delta}
                elif kind == "response.output_item.added" and ev.item.type == "reasoning":
                    yield {"type": "thinking"}
                elif kind in ("response.completed", "response.incomplete"):
                    final = ev.response
                elif kind == "error":
                    raise _stream_error(ev.code, ev.message)
                elif kind == "response.failed":
                    err = ev.response.error
                    raise _stream_error(err and err.code, err and err.message)
        if final is None:
            raise RuntimeError("OpenAI stream ended without a response")
        # #175: reasoning summary text is for tuning only -- logged, never yielded.
        thought = "".join(s.text for o in final.output if o.type == "reasoning"
                          for s in o.summary or [])
        if thought:
            _log.info("coach thinking %s (%s, %s tier): %s", TURN_TAG.get(), self.model,
                      thinking, thought)
        yield {"type": "usage", "usage": _usage_of(final).as_dict(), "model": self.model}
        return final

    def _cut(self, final) -> list[dict]:
        """A turn cut off by max_output_tokens -> one stop event (see ClaudeModel._cut).
        Any other incomplete reason ends the answer plainly."""
        d = final.incomplete_details
        if final.status != "incomplete" or getattr(d, "reason", None) != "max_output_tokens":
            return []
        _log.warning("coach answer hit max_output_tokens (%s): the cut-off tail is dropped",
                     self.model)
        return [{"type": "stop", "reason": "max_tokens"}]

    def run_stream(
        self,
        system: str,
        messages: list[dict],
        tools: list[dict],
        dispatch: Callable[[str, dict], str],
        force_tool: bool = False,
        thinking: str = "standard",
    ) -> Iterator[dict]:
        """The tool-use loop (base.Model.run_stream's event contract). An API failure
        the driver can act on raises CoachUserError with a plain message."""
        try:
            yield from self._run_stream(system, messages, tools, dispatch,
                                        force_tool, thinking)
        except openai.APIError as e:
            msg = _api_error_message(e)
            if msg is None:
                raise
            # Raised AFTER the except block (no __cause__/__context__): the SDK chain can
            # carry request headers (a key) into server.log.
            _log.warning("API error: %s status=%s code=%s", type(e).__name__,
                         getattr(e, "status_code", None), getattr(e, "code", None))
            err = CoachUserError(msg)
        else:
            return
        raise err

    def _run_stream(self, system, messages, tools, dispatch, force_tool, thinking):
        # Built ONCE: the system developer item + tools (+ cache key) are the cached
        # prefix and must stay byte-identical on every turn, the cap call included.
        base = self._request(system, _input(messages), tools, thinking)
        items = base["input"]          # system item, history; grows turn by turn
        if CHAT_ID.get():
            base["prompt_cache_key"] = CHAT_ID.get()
        for i in range(MAX_TOOL_ITERATIONS):
            kw = {**base, "input": list(items)}
            if force_tool and i == 0 and tools:
                kw["tool_choice"] = "required"
            final = yield from self._stream_turn(kw, thinking)
            calls = [o for o in final.output if o.type == "function_call"]
            if final.status == "incomplete" or not calls:
                yield from self._cut(final)
                return
            # ALL output items go back in order (each reasoning item before its call).
            items.extend(_replay(o) for o in final.output)
            for c in calls:
                try:
                    args = json.loads(c.arguments or "{}")
                except (ValueError, RecursionError):
                    args = None
                yield {"type": "tool", "name": c.name, "input": args or {}}
                try:
                    if not isinstance(args, dict):
                        raise TypeError("tool arguments were not a JSON object")
                    out = str(dispatch(c.name, args))
                except Exception as e:
                    out = f"error: {type(e).__name__}: {e}"
                items.append({"type": "function_call_output", "call_id": c.call_id,
                              "output": out})
        # Iteration cap: one answer from what was gathered. tools stay (prefix intact);
        # tool_choice "none" forbids another call.
        kw = {**base, "input": list(items)}
        if tools:
            kw["tool_choice"] = "none"
        final = yield from self._stream_turn(kw, thinking)
        yield from self._cut(final)

    def run(
        self,
        system: str,
        messages: list[dict],
        tools: list[dict],
        dispatch: Callable[[str, dict], str],
    ) -> RunResult:
        """Drains `run_stream`: the answer text plus the summed per-turn usage."""
        text = ""
        usage = TokenUsage()
        for ev in self.run_stream(system, messages, tools, dispatch):
            if ev["type"] == "text":
                text += ev["text"]
            elif ev["type"] == "usage":
                usage = usage + TokenUsage(**ev["usage"])
        return RunResult(text=text, usage=usage)


_KEY = "OpenAI rejected the API key (expired or revoked) — add a valid one in Settings."
_CREDIT = ("Your OpenAI account is out of credit — add credit in the OpenAI billing "
           "settings.")
_FORBIDDEN = "This API key isn't allowed to use the coach's model — check it in the OpenAI dashboard."
_MODEL = "OpenAI doesn't recognize the coach's model — pick one in Settings."
_RATE = "OpenAI's rate limit was hit — try again in a moment."
_TROUBLE = "OpenAI is having trouble right now — try again in a moment."


def _message(status: int | None, code: str | None) -> str | None:
    """A driver-facing message for an OpenAI failure they can act on, or None (stays
    masked). Keyed on the error `code` first: a mid-stream error carries no HTTP
    status. insufficient_quota is a 429 too, so it is checked before the rate limit."""
    if code == "insufficient_quota":
        return _CREDIT
    if code == "invalid_api_key" or status == 401:
        return _KEY
    if status == 403:
        return _FORBIDDEN
    if code == "model_not_found" or status == 404:
        return _MODEL
    if code == "rate_limit_exceeded" or status == 429:
        return _RATE
    if code == "server_error" or (status or 0) >= 500:
        return _TROUBLE
    return None


def _api_error_message(e: openai.APIError) -> str | None:
    """As claude._api_error_message: the plain message for `e`, or None (masked)."""
    if isinstance(e, openai.APIConnectionError):     # includes APITimeoutError
        return "Can't reach OpenAI — check your internet connection."
    return _message(getattr(e, "status_code", None), e.code)


def _stream_error(code, message) -> CoachUserError:
    """An `error` / `response.failed` event mid-stream. The detail is logged, never
    shown (nor logged: it can echo a key); an unmapped code reads as OpenAI having trouble."""
    _log.warning("OpenAI stream failed %s: code=%s", TURN_TAG.get(), code)
    return CoachUserError(_message(None, code) or _TROUBLE)
