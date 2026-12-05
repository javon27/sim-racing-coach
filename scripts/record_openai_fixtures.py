"""Dev-only: record REAL OpenAI Responses API output as test fixtures.

Never imported by simcoach, never shipped. Run from the worktree root:
    PYTHONPATH="$PWD" python scripts/record_openai_fixtures.py
Key comes from simcoach.secrets.get_api_key("openai") (never printed or written).

CONFIRMED FACTS (recorded 2026-12-02, openai SDK 3.62.2, model gpt-6-luna)
- usage fields: input_tokens, output_tokens, total_tokens,
  input_tokens_details.cached_tokens, output_tokens_details.reasoning_tokens.
- cache WRITE count exists: input_tokens_details.cache_write_tokens (+ cache_write_tokens_details
  {ttl_30m_tokens, ttl_12h_tokens}). Probe call 1: cache_write_tokens=4537, cached_tokens=0.
- cache hit: probe call 2 (identical request, store=False) had cached_tokens=4537 > 0,
  cache_write_tokens=0. input_tokens is the TOTAL (4663 both calls), cached is a subset.
- tool_choice="required" SUCCEEDED with reasoning effort "low" (one function_call item).
- reasoning items DO occur: classify.json output[0] is type "reasoning" with non-empty
  encrypted_content, summary=[], status=None, reasoning_tokens=54. reasoning_tokens varies
  (0 on the forced-tool calls, 54 on classify): never assume 0.
- reasoning BEFORE a function_call: stream_tool_call_reasoning.json. With
  tool_choice="required" it never appeared (3 attempts, effort medium/high/high: only
  [function_call]); with tool_choice="auto", effort "medium" it did on attempt 2 of 2
  (attempt 1 gave only [function_call]): turn1 output = [reasoning, function_call]. Turn 2
  replayed the stripped items + function_call_output and completed without a 400. So forced
  tool_choice appeared to suppress it (small sample); auto may or may not emit it per call.
- status "completed" on normal calls. CAPPED call (stream_incomplete.json, gpt-6.1-terra,
  effort none, max_output_tokens=16): terminal stream event is "response.incomplete" (no
  response.completed), status "incomplete", incomplete_details == {"reason":
  "max_output_tokens"}; usage is still present (output_tokens 16). SDK responses.stream()
  raises RuntimeError on it, so the capped mode uses raw create(stream=True).
- cache routing: prompt_cache_key="fixture-probe" accepted by Responses.create (SDK also has
  prompt_cache_options and prompt_cache_retention).
- stream_tool_call turn1 ran warm (cached 4537, write 0): cache_probe.first is the only
  cold-write sample.
- Gotcha: SDK model_dump of output items has None extras (async_, caller, namespace) and
  parsed_arguments; sending them back as input 400s ("Unknown parameter input[1].async_"),
  so strip None values and parsed_arguments (replay_items) before ANY replay.
- Gotcha: text.format json_object requires the word "json" in the input messages.
- stream_tool_call.json is {"turn1": <streamed call>, "turn2": <streamed call>}.
- reasoning effort "none" is MODEL-DEPENDENT (live smoke 2026-12-02): gpt-6.2-astra and
  gpt-6.2-sol 400 with unsupported_value on reasoning.effort ("Supported values are: 'low',
  'medium', 'high', 'xhigh', and 'max'"), and reject "minimal" too; gpt-6.1-terra and
  gpt-6-luna accept "none". "low" works on all four, as do "xhigh" and assistant-role
  string input items. Hence openai._lowest: "none" only for the known ids, else "low".
- caching on gpt-6.2-sol/-astra (live 2026-12-02, ~5.6k-token system prompt, identical
  request twice, prompt_cache_key set): a system prompt in `instructions` is NEVER cached
  there (write 0 / read 0, also with prompt_cache_options ttl 30m, also with a breakpoint on
  the user message); luna/terra did cache it. Sent instead as the FIRST input item
  {"role":"developer","content":[{"type":"input_text","text":...,
  "prompt_cache_breakpoint":{"mode":"explicit"}}]} with no `instructions`, all four models
  write on call 1 and read on call 2 (OpenAIModel.run_stream: write 6991 then read 6991/7028).
  The adapter sends it that way for every model. NOTE: the fixtures above were recorded
  with `instructions`; their request shapes predate this.
"""
import json
import pathlib
import sys

import openai

from simcoach.coach import AGENTIC_SYSTEM_PROMPT
from simcoach.coach_tools import TOOLS
from simcoach.secrets import get_api_key

OUT = pathlib.Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "openai"
BASE = {
    "model": "gpt-6-luna",
    "store": False,
    "include": ["reasoning.encrypted_content"],
    "reasoning": {"effort": "low"},
}
INSTR = AGENTIC_SYSTEM_PROMPT.format(car="Toyota GR010", speed_unit="km/h", temp_unit="C")
_t = next(t for t in TOOLS if t["name"] == "get_session_status")
TOOL = {
    "type": "function",
    "name": _t["name"],
    "description": _t["description"],
    "parameters": _t["input_schema"],
    "strict": False,
}
Q_TOOL = "What is the current session status? Use your tool."


def dump(name, obj):
    (OUT / name).write_text(json.dumps(obj, indent=1), encoding="utf-8")


def stream(client, **kw):
    with client.responses.stream(**kw) as s:
        events = [e.model_dump(mode="json") for e in s]
        final = s.get_final_response().model_dump(mode="json")
    return {"request": kw, "events": events, "final": final}


def replay_items(final):
    # SDK dumps carry None-valued extras (async_, caller, namespace) and parsed_arguments
    return [{k: v for k, v in i.items() if v is not None and k != "parsed_arguments"}
            for i in final["output"]]


def record_reasoning(client):
    """Reasoning item before a function_call, replayed on turn 2. Auto tool_choice, 2 attempts (required was tried 3x first)."""
    q = ("Compare my lap 5 with my lap 7: where did I lose the most time, and is it "
         "worth checking the session status before answering?")
    for effort in ("medium", "medium"):
        base = {**BASE, "reasoning": {"effort": effort}}
        t1 = stream(client, **base, instructions=INSTR, input=q, tools=[TOOL],
                    tool_choice="auto")
        kinds = [i["type"] for i in t1["final"]["output"]]
        print(effort, kinds)
        if "reasoning" not in kinds:
            continue
        call = next(i for i in t1["final"]["output"] if i["type"] == "function_call")
        t2 = stream(client, **base, instructions=INSTR, tools=[TOOL], input=[
            {"role": "user", "content": q}, *replay_items(t1["final"]),
            {"type": "function_call_output", "call_id": call["call_id"],
             "output": "Session: Spa, Toyota GR010, lap 7, dry, 24C track."}])
        dump("stream_tool_call_reasoning.json", {"turn1": t1, "turn2": t2})
        return
    print("no reasoning item appeared in 3 attempts")


def record_incomplete(client):
    """One real capped call: max_output_tokens=16 on gpt-6.1-terra, effort none."""
    # responses.stream() raises without a response.completed, so use raw create(stream=True)
    # (what the adapter does) and take the final response from the terminal event.
    kw = {"model": "gpt-6.1-terra", "store": False, "reasoning": {"effort": "none"},
          "max_output_tokens": 16, "instructions": "You are a racing coach.",
          "input": "Explain trail braking in detail, in at least 300 words."}
    with client.responses.create(stream=True, **kw) as s:
        events = [e.model_dump(mode="json") for e in s]
    f = events[-1]["response"]
    print(events[-1]["type"], f["status"], f["incomplete_details"])
    t = {"request": kw, "events": events, "final": f}
    dump("stream_incomplete.json", t)


def main():
    client = openai.OpenAI(api_key=get_api_key("openai"))
    if sys.argv[1:] == ["incomplete"]:
        return record_incomplete(client)
    if sys.argv[1:] == ["reasoning"]:  # only the reasoning fixture (saves API spend)
        return record_reasoning(client)
    dump("stream_text.json", stream(
        client, **BASE, instructions="You are a terse racing coach.",
        input="In one sentence, what is trail braking?"))
    # tool flow: turn 1 (forced tool call), turn 2 (output fed back)
    req1 = dict(BASE, instructions=INSTR, input=Q_TOOL, tools=[TOOL], tool_choice="required")
    t1 = stream(client, **req1)
    dump("stream_tool_call.json", {"turn1": t1, "turn2": None})
    out_items = replay_items(t1["final"])
    call = next(i for i in out_items if i["type"] == "function_call")
    req2 = dict(BASE, instructions=INSTR, tools=[TOOL], input=[
        {"role": "user", "content": Q_TOOL}, *out_items,
        {"type": "function_call_output", "call_id": call["call_id"],
         "output": "Session: Spa, Toyota GR010, lap 7, dry, 24C track."}])
    dump("stream_tool_call.json", {"turn1": t1, "turn2": stream(client, **req2)})
    # classify: non-streamed JSON
    rc = dict(BASE, instructions="Classify the question. Reply with JSON only.",
              input='Is "why am I slow in T3?" a setup, driving or race question? '
                    'Reply as JSON: {"kind": "..."}',
              text={"format": {"type": "json_object"}})
    dump("classify.json", {"request": rc,
                           "final": client.responses.create(**rc).model_dump(mode="json")})
    # cache probe: identical request twice
    rp = dict(BASE, instructions=INSTR, input=Q_TOOL, tools=[TOOL], tool_choice="required",
              prompt_cache_key="fixture-probe")
    calls = [stream(client, **rp) for _ in range(2)]
    dump("cache_probe.json", {"first": calls[0], "second": calls[1]})
    for c in calls:
        print(c["final"]["usage"])


if __name__ == "__main__":
    main()
