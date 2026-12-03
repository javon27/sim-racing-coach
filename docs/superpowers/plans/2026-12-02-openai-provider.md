# OpenAI Provider Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a driver run the coach on OpenAI with their own OpenAI key, picking Anthropic or OpenAI in Settings, with the full tool loop, thinking tiers, question sorter and cost meter working on both.

**Architecture:** A new `OpenAIModel` in `simcoach/model/openai.py` implements the existing `Model` protocol (`complete`, `run`, `run_stream`, `classify`, `can_force_tool`) on the **Responses API**, stateless (`store: false` plus replaying encrypted reasoning items, the same way `ClaudeModel` replays thinking blocks). The factory, secrets, pricing, settings and UI get a `provider` dimension. No coach, analysis or prompt code changes: this is the "swappable model" invariant (CLAUDE.md).

**Tech Stack:** Python 3 + the `openai` SDK (Apache-2.0), FastAPI sidecar, Svelte + TS frontend.

**Spec:** Issue #302 (scope cut to OpenAI only), plus the decisions below. There is no separate spec doc; this section is the spec.

## Decisions (made 2026-12-02 with the driver)

- **OpenAI only.** Local models (Ollama / LM Studio / llama.cpp speak Chat Completions) get their own adapter later under #302. Reason: OpenAI documents that "Starting with GPT-5.4, Chat Completions does not support tool calling with `reasoning_effort` values other than `none`", and GPT-6 Astra / GPT-6.1 Sol "require the Responses API for tool calling". The coach needs tools *and* thinking, so OpenAI must use Responses.
- **Curated tiers, no free-text model id.** The provider-neutral tiers are `deep` / `balanced` / `fast`, plus `cheapest` for the sorter. Each tier resolves per provider, and every resolved id is priced.
- **Stateless:** `store: false` and `include: ["reasoning.encrypted_content"]`, replaying the returned output items each tool turn. OpenAI keeps nothing, which matches Anthropic usage today.
- **One keyring entry per provider.** Switching provider never loses the other key.
- **Caching is deliberate, not assumed.** OpenAI caches implicitly: one automatic breakpoint, `ttl` default `30m`, for "gpt-5.6 and later models". The tool loop re-sends a ~3.5k-token prefix up to 9× per question, and cached input is ~95% cheaper (Balanced: $0.10 vs $2.00 per 1M). So the adapter must keep the prefix byte-stable, set `prompt_cache_key` to the chat id, and prove a hit on a real call. Do not opt into the `12h` TTL. The 30m default already outlives the time between laps, and the 12h write rate is higher.

## Global Constraints

- **Tier → model id** (prices are $/1M tokens, from developers.openai.com/api/docs/pricing, Standard tier, read 2026-12-02):

  | tier | anthropic | openai | openai input / cached / output |
  |---|---|---|---|
  | deep | `claude-opus-5` | `gpt-6.2-astra` | 8.00 / 0.40 / 40.00 |
  | balanced | `claude-sonnet-5` | `gpt-6.2-sol` | 2.00 / 0.10 / 10.00 |
  | fast | `claude-haiku-4-5-20251001` | `gpt-6.1-terra` | 1.00 / 0.05 / 5.00 |
  | cheapest | `claude-haiku-4-5-20251001` | `gpt-6-luna` | 0.10 / 0.01 / 0.50 |

- **Legacy aliases still resolve:** `opus`→`deep`, `sonnet`→`balanced`, `haiku`→`fast`. Existing `config.json` files hold `"model": "sonnet"` and must keep working.
- **Config:** new key `"provider": "anthropic"` (values `"anthropic"` | `"openai"`), env override `SIMCOACH_MODEL_PROVIDER` (already read by the factory; move it into `config.ENV`).
- **Keyring:** service `SimCoach`, users `anthropic_api_key` (unchanged) and `openai_api_key`. Env overrides `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`.
- **The `openai` SDK is imported only in `simcoach/model/openai.py`** (factory error text already demands this). Pin the exact version in `pyproject.toml` and add it to `THIRD_PARTY_NOTICES.md` (Apache-2.0). The installer must stay GPL-free.
- **Every user-facing string that names "Anthropic" or "Claude" names the selected provider instead.**

## Review Focus

1. **`strict` mode silently on.** Per the function-calling guide, "omitting `strict` attempts strict mode". Our tool schemas are not strict-compatible (optional properties, no `additionalProperties: false`). Expected: every converted tool carries `"strict": False`. Test: Task 2 `test_tools_convert_non_strict`.
2. **Fixtures invented from our own reading of the docs** (this repo's most common real defect: memory `tests-that-encode-the-bug`). Expected: stream and usage fixtures are recorded from one real OpenAI call, not hand-written. Test: Task 1 records `tests/fixtures/openai/*.json`; Tasks 2–3 load them.
3. **Reasoning items not replayed.** The guide says "any reasoning items returned in model responses with tool calls must also be passed back with tool call outputs". Expected: turn N+1's `input` contains turn N's reasoning item with `encrypted_content`, then its `function_call`, then the `function_call_output`. Test: Task 3 `test_tool_turn_replays_reasoning_and_call`.
4. **Switching provider in Settings without a restart.** `LazyModel` builds once at boot today, so a new model or provider never applies until the sidecar restarts. Expected: the next question uses the newly selected provider and model. Test: Task 4 `test_lazy_model_rebuilds_on_config_change`.
5. **No OpenAI key, or out of credit.** Expected: the plain-language messages "No OpenAI API key set — add one in Settings." and "Your OpenAI account is out of credit…", never a masked "coach error". The insufficient-quota case arrives as HTTP 429 with code `insufficient_quota` and must not read as a rate limit. Test: Task 3 `test_api_errors_map_to_user_messages`.
6. **Cache silently off.** Something volatile in `instructions` or `tools` (a timestamp, set-ordered tools, a per-turn value), or a missing `prompt_cache_key`, drops the hit rate to zero with no error. That multiplies the per-question cost by roughly 10–20× on tool-heavy questions. Expected: within one question, every turn's `instructions` + `tools` are byte-identical, and a real second call reports cached tokens > 0. Tests: Task 1 Step 3 (live hit), Task 3 `test_prefix_is_byte_stable_across_turns`.

---

### Task 1: SDK, recorded fixtures, wire-shape notes

**Files:**
- Modify: `pyproject.toml` (deps), `THIRD_PARTY_NOTICES.md`
- Create: `scripts/record_openai_fixtures.py` (dev-only, never shipped)
- Create: `tests/fixtures/openai/stream_text.json`, `stream_tool_call.json`, `classify.json`

**Interfaces:**
- Produces: the fixtures, i.e. lists of streamed event dicts (`event.model_dump()`) plus the final response dict. Also a header comment in the script recording the confirmed field names for `usage` (input, cached, output, and whether a cache-write count exists) and for `incomplete_details.reason`. The pricing page shows "30m write" columns, so a write count may exist.

- [ ] **Step 1:** Add `openai==<latest>` to `dependencies`, then `pip install -e .[dev]`. Record version and license in `THIRD_PARTY_NOTICES.md`.
- [ ] **Step 2:** Write the recorder. It uses `OPENAI_API_KEY`, model `gpt-6-luna`, `store=False`, `include=["reasoning.encrypted_content"]` and `reasoning={"effort": "low"}`, and makes three calls:
  - a plain question, streamed;
  - a question with one tool (any one real spec from `coach_tools`, converted per Task 2) and `tool_choice="required"`, streamed, then a second turn with the tool output;
  - a classify-style JSON request;
  - **a cache probe:** the tool question twice in a row, with the same `instructions` + `tools` (make `instructions` > 1024 tokens; padding with the real coach system prompt is fine) and the same `prompt_cache_key`, recorded to `cache_probe.json`.
  It dumps every event and the final response to the fixture files.
- [ ] **Step 3:** Run it with the driver's key, then inspect and write the answers in the script header:
  - Does `tool_choice="required"` work *with* reasoning on? (This decides `can_force_tool`.)
  - What are the exact usage field names?
  - Does the probe's second call report cached tokens > 0 with `store=False`? If not, stop and report: the cost plan depends on it.
  - Is there a separate cache-write count, and does the first call report one? (This decides Task 5's `cache_write` column.)
  - Does the installed SDK accept `prompt_cache_key` on `responses.create`? (The reference read so far confirmed `prompt_cache_options`; it did not confirm `prompt_cache_key`.) Use whichever per-request cache-routing field exists. If none does, record that, and Task 3 drops the key.
- [ ] **Step 4:** Commit the fixtures, the script and the dependency change. `git commit -m "OpenAI: pin SDK, record real Responses fixtures (#302)"`

### Task 2: `OpenAIModel` request building and usage mapping

**Files:**
- Create: `simcoach/model/openai.py`
- Modify: `simcoach/model/base.py` (move `_json_object` here from `claude.py` and import it in both)
- Test: `tests/test_openai_model.py`

**Interfaces:**
- Produces:
  - `class OpenAIModel(model: str, api_key: str, max_tokens: int = 4096)`.
  - `_tools(tools: list[dict]) -> list[dict]` maps `{"name","description","input_schema"}` to `{"type":"function","name","description","parameters":input_schema,"strict":False}`.
  - `_effort(tier: str) -> dict`: `quick`→`{"effort":"none"}`, `standard`→`{"effort":"medium"}`, `deep`→`{"effort":"xhigh"}` with `max_output_tokens` ≥ 32000. `standard` gets ≥ 16000, mirroring `ClaudeModel._tier_kw` headroom.
  - `_usage_of(resp) -> TokenUsage`: input = uncached input, cache_read = cached tokens, using Task 1's confirmed names. This is the only place that touches them.

- [ ] **Step 1:** Failing tests:
  - `test_tools_convert_non_strict`: every converted tool has `strict is False` and `parameters == input_schema`.
  - `test_effort_tiers`: the three mappings above.
  - `test_usage_from_recorded_fixture`: on `stream_text.json`'s final response, `TokenUsage.input + cache_read` equals the response's total input tokens.
  - `test_request_is_stateless`: the request kwargs include `store=False`, `include=["reasoning.encrypted_content"]` and `instructions=system`.
- [ ] **Step 2:** Run `pytest tests/test_openai_model.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement the helpers and the `__init__`, which builds `openai.OpenAI(api_key=…)`.
- [ ] **Step 4:** Run the tests. Expected: PASS. Commit.

### Task 3: `OpenAIModel` streaming tool loop, `complete`, `classify`, errors

**Files:**
- Modify: `simcoach/model/openai.py`, `simcoach/model/base.py` (`CHAT_ID`), `simcoach/server/coach_ws.py:359`
- Test: `tests/test_openai_model.py`

**Interfaces:**
- Consumes: Task 2 helpers. Fixture event shapes come from Task 1.
- Produces: `run_stream(system, messages, tools, dispatch, force_tool=False, thinking="standard") -> Iterator[dict]`, emitting exactly the events documented in `base.Model.run_stream` (`tool`, `text`, `thinking`, `usage` with `"model"`, `stop`). Also `run`, `complete`, `classify(prompt, schema, *, timeout)`, and `can_force_tool: bool` (the value Task 1 Step 3 found). Raises `CoachUserError` for actionable API errors.

Loop: same structure and `MAX_TOOL_ITERATIONS = 8` as `claude.py` (import the constant). Each turn:
1. Stream `responses.create(stream=True, …)`. Yield `text` per `response.output_text.delta` and `thinking` when a reasoning output item is added. Usage comes from the completed response.
2. If the completed output contains `function_call` items, append **all** output items as returned (reasoning first) to `input`. Then for each call, yield `tool`, `dispatch(name, json.loads(arguments))`, and append `{"type":"function_call_output","call_id":…,"output":str}`. On a dispatch exception the output is `"error: <Type>: <msg>"`.
3. Otherwise yield `stop` if `status == "incomplete"` and the reason is the max-output one, then return.
4. After the cap, make one tool-free call.

Caching:
- `instructions` and `tools` are computed **once per `run_stream` call** and reused unchanged on every turn, including the tool-free cap call. That call keeps `tools` and sets `tool_choice="none"` instead of dropping `tools`, so the prefix stays identical.
- The cache-routing key (the Task 1 field, e.g. `prompt_cache_key`) is `CHAT_ID.get()`, omitted when empty. `CHAT_ID` is a new `ContextVar[str]` in `simcoach/model/base.py` next to `TURN_TAG`. `simcoach/server/coach_ws.py:359` sets it to the same chat id it puts in `TURN_TAG`; leave it empty for a brand-new chat with no id yet.

`force_tool` sets `tool_choice="required"` on turn 0 only. Reasoning summary text, if any, is logged at INFO with `TURN_TAG`, never yielded.

- [ ] **Step 1:** Failing tests, driven by a fake client replaying Task 1 fixtures:
  - `test_stream_text_events`: the concatenated text deltas equal the fixture answer, and exactly one usage event carries `model`.
  - `test_tool_turn_replays_reasoning_and_call`: the second request's `input` ends with `[reasoning(with encrypted_content), function_call, function_call_output]` in that order, and `call_id` matches.
  - `test_dispatch_error_becomes_tool_output`.
  - `test_iteration_cap_makes_tool_free_call`.
  - `test_force_tool_first_turn_only`.
  - `test_max_output_tokens_yields_stop`.
  - `test_classify_returns_object_and_usage`, `test_classify_never_raises` (timeout → `(None, TokenUsage())`).
  - `test_prefix_is_byte_stable_across_turns`: across a 3-turn tool loop plus the cap call, `json.dumps(kwargs["instructions"])` and `json.dumps(kwargs["tools"], sort_keys=False)` are identical on every request. Mirror `tests/test_prompt_caching.py`.
  - `test_cache_key_is_chat_id`: with `CHAT_ID` set to `"c1"`, every request carries the routing key `"c1"`; with it unset, no request carries the key.
  - `test_cached_tokens_map_to_cache_read`: `cache_probe.json`'s second response gives `TokenUsage.cache_read > 0`.
  - `test_api_errors_map_to_user_messages`: 401 → key rejected; 429 with `code=="insufficient_quota"` → out of credit; plain 429 → rate limit; 404 → model not recognized; connection error → can't reach OpenAI; 5xx → trouble.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. `classify` uses `with_options(timeout=timeout, max_retries=0)`, `effort` `"none"`, `max_output_tokens=256`, JSON requested in words (as Claude does), parsed with `_json_object`.
- [ ] **Step 4:** Run, then the full `pytest -q`. Expected: PASS. Commit.

### Task 4: Provider in config, secrets, factory and live rebuild

**Files:**
- Modify: `simcoach/config.py`, `simcoach/secrets.py`, `simcoach/model/factory.py`, `simcoach/server/__main__.py:30`
- Test: `tests/test_factory.py`, `tests/test_secrets.py`

**Interfaces:**
- Produces:
  - `secrets.get_api_key(provider: str = "anthropic")`, `set_api_key(key, provider="anthropic")`, `has_api_key(provider="anthropic")`, `clear_api_key(provider="anthropic")`. Existing call sites keep working unchanged.
  - `factory.TIERS: dict[str, dict[str, str]]` (the Global Constraints table), `factory.resolve(provider, name) -> str`, and `make_model(provider=None, model=None, api_key=None)`, where provider defaults to `config["provider"]`.
  - `make_classifier(name, provider=None)` caches per `(provider, model_id, key)`.
  - `LazyModel()` takes no args. On every call it reads `config.load_config()` and rebuilds when `(provider, model, key)` changes; the rebuild happens under the existing lock.
- Removes: `SUPPORTED`/`PLANNED` become `SUPPORTED = ("anthropic", "openai", "fake")`, `PLANNED = ("gemini", "local")`. Update `simcoach/model/__init__.py` exports.

- [ ] **Step 1:** Failing tests:
  - `test_resolve_tiers_and_legacy_aliases`: `resolve("openai","sonnet") == "gpt-6.2-sol"` and `resolve("anthropic","deep") == "claude-opus-5"`.
  - `test_make_model_openai_requires_openai_key`: the message is exactly "No OpenAI API key set — add one in Settings.".
  - `test_keys_are_per_provider`: setting the openai key leaves the anthropic key untouched.
  - `test_lazy_model_rebuilds_on_config_change`: two calls with the config's provider switched between them build two different impls.
  - `test_unknown_provider_in_config_falls_back_to_anthropic` (a hand-edited config).
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Add `"provider": "anthropic"` to `config.DEFAULTS`, map `SIMCOACH_MODEL_PROVIDER` in `ENV`, and change the default `"model"` to `"balanced"`.
- [ ] **Step 4:** Run the full `pytest -q`. Expected: PASS. Commit.

### Task 5: Pricing

**Files:**
- Modify: `simcoach/pricing.py` (docstring date, source URL, rows)
- Test: `tests/test_pricing.py`

- [ ] **Step 1:** Failing test `test_openai_prices`. It checks `estimate_cost(TokenUsage(input=1_000_000, output=1_000_000, cache_read=1_000_000), "gpt-6.2-sol") == 2.00 + 10.00 + 0.10`, and that every id in `factory.TIERS["openai"]` is priceable (not `None`).
- [ ] **Step 2:** Add the four OpenAI rows. The `cache_write` column comes from what Task 1 found. If there's no write count in usage, use the input rate and say so in the docstring.
- [ ] **Step 3:** Run. Expected: PASS. Commit.

### Task 6: Server routes

**Files:**
- Modify: `simcoach/server/settings_routes.py` (`_settings_view`, `/settings/api-key`, `/settings/test-key`, the whitelist)
- Test: `tests/test_server_settings.py`

**Interfaces:**
- Produces:
  - `GET /settings` adds `"api_keys_set": {"anthropic": bool, "openai": bool}`; `api_key_set` stays true for the *selected* provider.
  - `POST /settings/api-key` takes `{"key", "provider"?}`; provider defaults to the selected one and must be in `SUPPORTED` minus `fake`, otherwise 400.
  - `/settings/test-key` tests the selected provider.
  - `PUT /settings` accepts `provider` only when it's in `("anthropic","openai")`.

- [ ] **Step 1:** Failing tests:
  - `test_set_openai_key_by_provider`
  - `test_settings_reports_keys_per_provider`
  - `test_put_rejects_unknown_provider`
  - `test_test_key_uses_selected_provider` (monkeypatched `make_model`)
- [ ] **Step 2–3:** Implement, then run `pytest tests/test_server_settings.py -q`. Expected: PASS. Commit.

### Task 7: Settings UI

**Files:**
- Modify: `frontend/src/lib/api.ts` (`SettingsResponse.provider`, `api_keys_set`, `setApiKey(key, provider?)`), `frontend/src/lib/SettingsScreen.svelte:658-712`
- Test: `frontend/src/lib/SettingsScreen.test.ts`

Requirements:
- A new **Provider** select (Anthropic | OpenAI) above Model.
- **Model** options become Deep / Balanced / Fast. The tooltip names the provider's three models.
- The **API key** label and tooltip name the selected provider ("Your OpenAI API key…"), and the set/not-set badge reads `api_keys_set[provider]`. Saving a key sends the provider.
- **About → API key** shows the selected provider's state.
- A stored legacy `"sonnet"` renders as Balanced.

- [ ] **Step 1:** Failing tests:
  - `switching provider relabels the key field`
  - `saving a key sends the selected provider`
  - `legacy sonnet shows as Balanced`
- [ ] **Step 2–3:** Implement, then run `npx vitest run src/lib/SettingsScreen.test.ts` and `npx svelte-check --threshold error`. Expected: PASS, 0 errors. Commit.

### Task 8: Docs, packaging and the rig eval

**Files:**
- Modify: `README.md` (Getting started step 2, the "Bring your own key" paragraph), `site/index.html` (key copy), `packaging/` spec (hidden imports for `openai` if PyInstaller misses any)

- [ ] **Step 1:** Update the copy to "your own Anthropic or OpenAI API key". Build the installer (`packaging/README.md`), confirm the GPL check passes and the frozen sidecar imports `openai`.
- [ ] **Step 2 (rig-verify):**
  - Take one stored session and ask the same 8 questions on Anthropic Balanced, OpenAI Balanced (`gpt-6.2-sol`) and OpenAI Fast (`gpt-6.1-terra`, half Balanced's price). If Fast matches Balanced on the checks below, recommend it as the OpenAI default in the PR. The default stays Balanced until the driver decides. The mix: setup, braking, consistency, "which corner cost me time", and one race-strategy question.
  - For each answer, check that every number it states appears in a tool result.
  - Record the chat meter's cost for each question, plus the cached share of input: the `cache_read` / (`input` + `cache_read`) ratio from the stored usage. A tool-heavy question should show a majority cached; if it doesn't, Review Focus 6 has regressed.
  - Record the pass/fail table in the PR. Any invented number blocks "supported"; until it passes, the Provider select labels OpenAI "(beta)".
- [ ] **Step 3:** Commit with `Refs #302`, not `Fixes`, because local models remain open under #302.
