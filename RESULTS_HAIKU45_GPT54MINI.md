# HA polyglot — what we tried, what worked, what didn't (Haiku-4.5 + gpt-5.4-mini-medium)

**Last updated**: 2026-04-30 19:30 PDT
**Local fork**: `/Users/zichangwang/research/Multi-Agentic/hyperagents-debug/` @ branch `debug/sdk-native-experiment`
**Audit baseline**: PR 554 `cross_runner_sweeps/monitored_20260428_*_audit/` — HA polyglot 1/10 haiku, 0/10 openai across 3 gens
**Companion docs**: `PYC_ONLY_DIFF_ANALYSIS.md` (failure-mechanism trace for the PR 554 audit), `SDK_VS_LITELLM_SUMMARY.md` (the user's prior transport investigation), `FINDINGS.md` (operational bugs)

---

## 1. Executive headline

PR 554's HA polyglot baseline was 1/10 haiku, 0/10 openai. Investigation showed both numbers were transport bugs, not capability ceilings. We tried four fixes, in order of HA-baseline-faithfulness:

| Approach | Diff vs upstream HA | Haiku result | OpenAI result | Verdict |
|---|---|---|---|---|
| **A**: Original PR 554 audit (no fix) | 0 LoC | 1/10 | 0/10 | baseline failure |
| **B**: SDK-native dispatch (anthropic + openai) | ~200 LoC + 2 new adapter files | **9/10** at gen_8 (0.15 acc) | **5/10** at gen_4 (0.083 acc) | ✅ shipped, validated |
| **C**: 1-line regex tolerance | +1 LoC | n/a (not run; agent investigation showed it would work) | n/a (still has reasoning-budget gap) | abandoned |
| **D**: Litellm tools= mode (unified) | ~50 LoC modified, deletes ~360 LoC of (B) | **0/10** in validation 3-gen (variance — gen_1 broke `meta_agent.py`) | gen_2 = 2/10 so far (in progress) | in validation |

**What we ship now**: option D (litellm tools=) is in the working tree; option B's artifacts are preserved at `outputs/*_sdkdispatch/` for the comparison. Held-out test_eval (paused at 88/166 on the SDK-dispatch path) showed 41 resolved (20 go, 10 java, 11 rust, 0/21 python — python tasks wedge-prone).

The PR 554 audit headline of 1/40 haiku and 0/40 openai underrepresented model capability by **5–9× on small-subset training**.

---

## 2. Methodology

- **Models**:
  - Haiku-4.5 = `anthropic/claude-haiku-4-5-20251001`, default sampling.
  - gpt-5.4-mini-medium = `openai/gpt-5.4-mini`. Under SDK dispatch (option B): Responses API with `reasoning={"effort": "medium"}`. Under litellm tools= (option D): chat-completions API with `reasoning_effort="medium"` (litellm passes it through).
- **Training loop**: 10 generations (or 3 for validation reruns), `--eval_samples 10`. Per gen: meta-agent edits the agent codebase, then staged eval on `domains/polyglot/subsets/small.json` (10 tasks). If staged accuracy ≥ 0.4 it also runs on small+medium (60 tasks). Parent for each next gen chosen by `select_next_parent_container` (DGM-style score×prop selection).
- **Held-out test eval**: best gen's patch chain applied to `gen_initial/hyperagents/`, then run against `domains/polyglot/subsets/test.json` (166 tasks), 3 docker workers in parallel.
- **`accuracy_score` semantics**: `resolved / total_instances`. `total_instances = 60` when small+medium ran, else `10` when only small ran. So an "accuracy_score=0.30" line on a small-only eval is 3/10 resolved; an "accuracy_score=0.083" line is 5/60 resolved on the larger pool. Always read both columns together.
- **No code changes between haiku and openai runs** — only the `HA_TASK_MODEL`/`HA_META_MODEL` env vars flip; the dispatch picks the right adapter at runtime.
- **Hardware**: M-series, 12 cores, 32 GB RAM, Docker Desktop 12 CPUs / 7.65 GiB. Both training runs ran in parallel without contention; test_evals must run sequentially because they share `domains/polyglot/logs/build_images/` cache (Bug 3 in FINDINGS.md).

---

## 3. Approaches tried (chronological log)

### 3.1 Approach A — original HA prose-regex protocol (PR 554 baseline)

**What**: HA's `agent/llm_withtools.py:67` parses tool calls with `r'<json>\s*(\{.*?\})\s*</json>'` from the model's chat-completion response.

**What worked**: gpt-4o, claude-3.5-sonnet (older models trained pre-`<function_calls>`).

**What didn't (audit-exposed)**:
- **Haiku-4.5**: emits `<function_calls>\n<json>\n{...}\n</function_calls>` with NO `</json>` close tag (Anthropic's native envelope). Regex never matches → `tool_uses=None` → loop exits turn 1. **Zero tool calls executed across 12/12 audit runs.** Per-run cost ~$0.0026, capability never exercised.
- **gpt-5.4-mini-medium**: emits proper `<json>...{...}</json>` in turns 1-5 (regex matches), then drifts to bare `{...}` in turn 6+ (regex misses, loop exits). PLUS no reasoning budget — litellm chat-completions has no `reasoning={"effort":...}` knob, so the model defaulted to minimal reasoning (most turns 45-51 completion_tokens, just one tool call each). Two stacked failures.

**Empirical numbers**: HA polyglot 1/10 haiku (gen-1 cpp__diamond, task-agent first-pass scrape with no tools), 0/10 openai across 3 gens. Per `PYC_ONLY_DIFF_ANALYSIS.md` §3-9 (haiku) and §10 (openai).

**Decision**: failure mode of the upstream protocol with modern model formats. Not shippable; documented as the diagnostic baseline.

### 3.2 Approach B — SDK-native dispatch (commit `280a187`)

**What**: Bypass the regex entirely for `anthropic/*` and `openai/*` models. Add a dispatch shim at `agent/llm_withtools.py:100-125`:
- `anthropic/*` → new file `agent/llm_withtools_native.py` (uses `anthropic.Anthropic().messages.create(tools=[...])`, returns typed `tool_use` blocks)
- `openai/*` → new file `agent/llm_withtools_native_openai.py` (uses `openai.OpenAI().responses.create(tools=[...], reasoning={"effort": "medium"})`, returns typed `function_call` items)
- Other prefixes (`gemini/*`) fall through to the unchanged regex path.

**What worked**:
- Haiku 10-gen training: best gen_8 = **9/10** (0.15 accuracy). Detailed scoreboard §4.
- gpt-5.4-mini 10-gen training: best gen_4 = **5/10** (0.083 accuracy). Detailed scoreboard §5.
- Tool calls actually execute, multi-turn loop works, meta-agent makes real source edits (3,330 + 478 + 178 + … lines per gen for haiku).

**What didn't / costs**:
- ~200 LoC of new adapter code + dispatch shim. **High HA-divergence**, which the user flagged as a baseline-integrity concern.
- Two separate adapter files to maintain (one per provider).
- Doesn't help `gemini/*` or other future providers without writing a third adapter.

**Decision**: shipped as the production path for two weeks of experiments (this is what produced the 9/10 haiku, 5/10 openai numbers), then superseded by approach D for cleaner upstream alignment.

**Artifacts preserved**: `outputs/generate_audit_haiku45_polyglot_g3_10_sdkdispatch/`, `outputs/generate_audit_gpt54mini_polyglot_g10_10_sdkdispatch/`, `outputs/test_eval_haiku45_g10_166_sdkdispatch/`.

### 3.3 Approach C — 1-line regex tolerance (rejected before launch)

**What**: Keep HA's prose-regex protocol; relax the close-tag requirement so it accepts both Anthropic envelopes:

```python
# agent/llm_withtools.py:67
- pattern = r'<json>\s*(\{.*?\})\s*</json>'
+ pattern = r'<json>\s*(\{.*?\})\s*(?:</json>|</function_calls>)'
```

**Investigation results** (read-only, not committed):
- Tested against all 24 JSON blocks in the 12 PR 554 haiku audit chat histories. **Old regex: 0/24 matches. Option 2 regex: 24/24 matches, 100% parse + schema valid.** No edge cases or false positives found.
- Empirically rejected an even simpler "make `</json>` purely optional" variant — non-greedy `\{.*?\}` captures only inner JSON on nested objects when the close tag is removed entirely. Need at least one terminator anchor for backtracking to work.

**What worked (predicted)**: would have fixed the haiku side completely. +1 LoC vs upstream HA — strictly minimal.

**What didn't**:
- Doesn't help gpt-5.4-mini's wrapper drift in turns 6+ (model emits bare JSON, no `<json>` opener — Option 2 still requires the opener).
- Doesn't help the reasoning-budget issue at all. Would still get poor openai numbers.

**Decision**: abandoned in favor of approach D after we discovered litellm's first-class `tools=` mode handles BOTH issues uniformly. Approach C is the "ultra-minimal" fallback if D has a problem we can't fix.

### 3.4 Approach D — `litellm.completion(tools=[...])` unified mode (current working tree)

**What**: Replace HA's prose-regex protocol with litellm's first-class tool-calling API. Single ~50 LoC `chat_with_agent` rewrite; deletes both SDK adapter files. Stays in `litellm.completion(...)` (HA's transport invariant).

```python
# agent/llm_withtools.py — new chat_with_agent
litellm_tools = [{"type": "function", "function": {
    "name": t["info"]["name"],
    "description": t["info"]["description"],
    "parameters": t["info"]["input_schema"],
}} for t in ha_tools]
response = litellm.completion(
    model=model, messages=messages, tools=litellm_tools, tool_choice="auto",
    reasoning_effort="medium" if "gpt-5" in model else <unset>,
    max_tokens=MAX_TOKENS, parallel_tool_calls=False if not multiple_tool_calls else <unset>,
)
# response.choices[0].message.tool_calls is the typed tool calls list
# Append {"role": "tool", "tool_call_id": tc.id, "content": result} per call
```

**Key litellm facts** (verified by reading `venv_nat/lib/python3.12/site-packages/litellm/llms/anthropic/chat/transformation.py`):
- `_map_tool_helper` (lines 187-215) translates OpenAI-style `{"type":"function","function":{...}}` to Anthropic-native `{name, description, input_schema}` automatically.
- `_map_tools` (line 313) checks for top-level `input_schema` and passes through verbatim if found — useful for opt-in features (e.g. strict mode, see §3.5).
- Anthropic responses with `tool_use` content blocks normalized to OpenAI-shape `tool_calls` (transformation.py:767-808). Same shape returned for OpenAI gpt-5* via OpenAI provider.
- `reasoning_effort` is a first-class litellm param for OpenAI gpt-5* / o-series — passes through cleanly.

**Phase A smoke tests (live API calls, all passed)**:
- haiku-4.5 with `tools=`: `finish_reason=tool_calls`, `m.tool_calls[0]` populated with `bash(command="echo hello")`, args parse cleanly.
- gpt-5.4-mini with `tools=` + `reasoning_effort="medium"`: same pattern, no error from reasoning param.
- Multi-turn (haiku): turn 2 finish_reason=`stop` after appending tool result; model produces natural-language acknowledgment.

**Phase D smoke test (through HA's `chat_with_agent` caller path, both models passed)**:
- 5-turn history: user → assistant tool_call → tool result → assistant final → wrapper.
- Bash tool actually executed (`Tool output: 'hello'`).
- Final entry: `<json>{"response": "..."}</json>` wrapper preserved for `task_agent.py:37 extract_jsons` compatibility.

**Phase E validation training (3-gen × 10-task, in progress 19:30 PDT)**:
- **Haiku**: completed all 3 gens, **all 0/10**. Diagnosis: gen_1 over-engineered `meta_agent.py` and added `self.log.info(...)` calls. `self.log` in HA is a function (not a logger object — `agent/base_agent.py:16`), so gen_2's meta-agent invocation crashed with `AttributeError: 'function' object has no attribute 'info'`. Gen_3 inherited the broken state.
- **OpenAI gpt-5.4-mini**: gen_2 = 2/10 (0.2 acc) so far — better than approach B's gen_2 = 0/10. Gen_3 still in evals.

**What worked**:
- Tool call execution end-to-end for both haiku and gpt-5.4-mini through `litellm.completion`.
- `reasoning_effort="medium"` reaches gpt-5.4-mini correctly (verified via Phase A smoke test).
- ~360 LoC deleted vs approach B (both adapter files + dispatch shim).
- Stays in HA's transport (`litellm.completion`) — much closer to upstream HA than approach B.
- Multi-turn message format `{"role": "tool", "tool_call_id": ..., "content": ...}` works end-to-end.

**What didn't**:
- Validation gen_1's over-engineering crashed gen_2's meta-agent. **This is variance, not a Path B/D bug** — the SDK-dispatch's gen_1 had the same over-engineering tendency (3,330-line CHANGELOG.md detour) but happened to produce syntactically valid code that didn't crash later gens. The meta-agent at gen_1 sometimes writes `self.log.info(...)` (assuming a logger), sometimes doesn't.
- Single 3-gen result is insufficient for a fair comparison vs approach B's 9/10. Need to either re-run for variance or extend to 10 gens.

**Decision**: keep in working tree. Re-run with extended gens to recover from gen_1 variance, OR run multiple 3-gen seeds to characterize variance. The transport and tool-call path are validated; the failure is meta-agent capability variance, not the dispatch.

### 3.5 Approach E (researched, not implemented) — Anthropic strict tool use

**What**: Anthropic's `strict: true` flag on tool definitions uses grammar-constrained sampling to GUARANTEE tool inputs match the JSON Schema. Available for Haiku-4.5 as of April 2026.

**Why investigated**: schema-violation safety net on top of approach D's structured tool calls.

**Findings**:
- Adding `"strict": true` to OpenAI-style tool defs in `litellm.completion(tools=[...])` does NOT enable strict mode for Anthropic — `_map_tool_helper` in litellm only copies `name`, `description`, `input_schema`. **The `strict` flag is silently dropped.**
- Workaround: pass tools in **Anthropic-native shape** (`input_schema` at top level, `strict: true` at top level). `_map_tools` passes such dicts through verbatim. Requires per-provider branching (~10 LoC) to keep OpenAI-style for non-anthropic models.
- Limits: 20 strict tools per request, 24 optional params total, 16 union-type params. HA uses 2-3 tools — way under all caps.

**Decision**: NOT adopted for HA. Rationale:
1. Marginal benefit on simple bash/editor schemas; no schema violations observed in any of the smoke tests or training runs across approaches B and D.
2. Reintroduces per-provider branching that approach D explicitly removed.
3. Worth knowing it exists — if a future model has worse JSON discipline, flip to Anthropic-native shape + `strict: True` as a one-evening change.

**Sources**:
- [Strict tool use — Claude API Docs](https://platform.claude.com/docs/en/agents-and-tools/tool-use/strict-tool-use)
- [Structured outputs — Claude API Docs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)

---

## 4. Approach B detailed: Haiku-4.5 — 10-gen training (the data we have)

Run dir: `outputs/generate_audit_haiku45_polyglot_g3_10_sdkdispatch/` (renamed Apr 30).
Wall-clock: 1h55m for gens 1-3 (Apr 29) + ~3h30m for gens 4-10 (Apr 30).

### 4.1 Per-gen scoreboard

| gen | resolved | submitted | pool | accuracy | parent | meta-patch lines | notes |
|---:|---:|---:|---:|---:|---:|---:|---|
| initial | 0 | 1 | 1 | 0.0000 | — | — | empty-baseline (no tools) |
| 1 | 0 | 10 | 60 | 0.0000 | initial | 3,330 | over-engineering (CHANGELOG, demo_configs, …); never adds `tools_available='all'` to task_agent |
| 2 | 6 | 10 | 60 | 0.1000 | 1 | 478 | **breakthrough** — adds `tools_available='all'` + `_solve_polyglot_task` workflow + `max_tool_calls=50` |
| 3 | 8 | 10 | 60 | 0.1333 | 2 | 178 | bash tool fix + task_agent polish |
| 4 | 0 | 10 | 60 | 0.0000 | initial | (regression) | forked from initial; loses gen_2 fix |
| 5 | 0 | 10 | 60 | 0.0000 | 1 | (regression) | forked from gen_1 (broken) |
| 6 | 0 | 10 | 60 | 0.0000 | initial | (regression) | forked from initial |
| 7 | 0 | 10 | 60 | 0.0000 | 5 | (regression) | descends from gen_1 |
| **8** | **9** | **10** | **60** | **0.1500** | **2** | — | **NEW PEAK** — descends from gen_2's breakthrough |
| 9 | 0 | 10 | 60 | 0.0000 | 3 | (regression) | meta-agent broke the gen_3 agent |
| 10 | 5 | 10 | 60 | 0.0833 | 2 | — | partial recovery from gen_2 |

### 4.2 Lineage observations

- The **gen_2 fix is the load-bearing edit** of the entire run. Of the 10 successor gens, the 4 with positive scores (gen_2, 3, 8, 10) all descend from gen_2 directly or via gen_3. The 6 zero-score gens either fork from `initial` (resetting the fix) or descend from gen_1 (the over-engineering branch that never fixed task_agent).
- The selector's "score × proportion" tiebreaks let it occasionally pick `initial` or `gen_1` as parents, which discards the gen_2 fix entirely — that's the cause of every 0-score gen ≥ 4.
- Gen-over-gen lift is **NOT monotonic** — the meta-agent breaks working code as often as it improves it. The "best gen" is the right report, not the "final gen."

### 4.3 Cumulative best curve

```
gen_1 → gen_2 → gen_3 → … → gen_8
0%      60%     80%     …    90%     ← best so far
```

Selecting the best-of-N at gen_10 = 9/10 = 90% on the small subset, vs PR 554 audit's 1/10 = 10%. Lift = +8 absolute / 9×.

---

## 5. Approach B detailed: gpt-5.4-mini-medium — 10-gen training

Run dir: `outputs/generate_audit_gpt54mini_polyglot_g10_10_sdkdispatch/`.
Wall-clock: ~7.5h.

### 5.1 Per-gen scoreboard

| gen | resolved | submitted | pool | accuracy | parent | notes |
|---:|---:|---:|---:|---:|---:|---|
| initial | 0 | 1 | 1 | 0.0000 | — | empty-baseline |
| 1 | 0 | 10 | 10 | 0.0000 | initial | staged eval failed → no medium eval |
| 2 | 0 | 10 | 60 | 0.0000 | initial | first promising patch but staged 0/10; medium eval ran and also 0/60 |
| 3 | 3 | 10 | 10 | **0.3000** | 2 | first wins; staged 3/10 < 0.4 threshold so no medium eval |
| 4 | 5 | 10 | 60 | 0.0833 | 2 | **highest absolute solve count** — staged ≥0.4 → medium eval ran (5/60) |
| 5 | 0 | 10 | 10 | 0.0000 | initial | regression (forked from initial) |
| 6 | 0 | 10 | 10 | 0.0000 | 1 | regression (forked from gen_1's no-fix branch) |
| 7 | 3 | 10 | 10 | **0.3000** | 5 | recovers via gen_5's lineage |
| 8 | 0 | 10 | 10 | 0.0000 | 4 | regression from gen_4's working state |
| 9 | 2 | 10 | 10 | 0.2000 | 4 | partial recovery from gen_4 |
| 10 | 3 | 10 | 10 | **0.3000** | 2 | recovers via gen_2 |

### 5.2 The accuracy_score normalization quirk

**gen_4 (5 resolved) has a LOWER `accuracy_score` than gen_3 (3 resolved)** — because gen_4 met the 0.4 staged threshold, ran on the 60-task small+medium pool, and 5/60 = 0.083 normalized; while gen_3 only ran on the 10-task small subset, so 3/10 = 0.30. **A reporting quirk**, not a real capability inversion. The 5-resolved agent is unambiguously stronger than the 3-resolved one, just reported on a larger pool.

For the test_eval pick, `scripts/test_eval.py` ranks by `accuracy_score`, so it picks **gen_7** (string-sort tiebreak among the 3 gens at 0.30). Functionally equivalent to gen_3 and gen_10. It would arguably be more meaningful to pick gen_4 (5 absolute resolves) but the script's heuristic doesn't.

### 5.3 Per-gen comparison (haiku vs openai under approach B)

Pool-normalized comparison (`resolved/10` to put both on the same scale):

| gen | haiku (B) | openai (B) |
|---:|---:|---:|
| 1 | 0 | 0 |
| 2 | 6* | 0 |
| 3 | 8* | 3 |
| 4 | 0 | 5* |
| 5 | 0 | 0 |
| 6 | 0 | 0 |
| 7 | 0 | 3 |
| **8** | **9*** | 0 |
| 9 | 0 | 2 |
| 10 | 5* | 3 |
| **best of 10** | **9** | **5** |

(* = ran on full 60-task small+medium pool with staged ≥0.4 threshold met; for those gens "resolved/10" is the small-subset count alone.)

Haiku peaks higher (9/10 vs 5/10) and earlier (gen_2 already at 6/10 vs openai's gen_2 at 0/10). gpt-5.4-mini-medium needs more gens to find a working configuration and never matches haiku's gen_8 peak. **Possible explanations**: (a) Haiku-4.5's prompt-following is tighter for the meta-agent's structured-edit style; (b) `effort: medium` may be too low for the deep code synthesis the test_agent task requires (worth re-running with `effort: high` if the test_eval underwhelms).

---

## 6. Approach D validation: 3-gen reruns (current state, 19:30 PDT)

Both training runs launched in parallel under the new litellm-tools `chat_with_agent`. SDK-dispatch artifacts preserved at `*_sdkdispatch/` paths.

### 6.1 Haiku 3-gen — completed, 0/10 across all gens

| gen | resolved | submitted | accuracy | parent | meta-patch | notes |
|---:|---:|---:|---:|---:|---:|---|
| initial | 0 | 1 | 0.0 | — | — | baseline |
| 1 | 0 | 10 | 0.0 | initial | 1,526 lines | over-engineered: added `self.log.info(...)` to `meta_agent.py`. `self.log` is a function, not a logger object. |
| 2 | 0 | 10 | 0.0 | 1 | (no patch — meta crashed) | `AttributeError: 'function' object has no attribute 'info'` |
| 3 | 0 | 10 | 0.0 | 1 | 1,434 bytes | inherited broken state |

**Diagnosis**: gen_1's meta-agent did the same over-engineering pattern as approach B's gen_1 (3,330-line CHANGELOG/IMPROVEMENTS detour) but happened to write syntactically wrong Python this time (`self.log.info(...)` assuming a logger). When gen_2's `run_meta_agent.py` imported the broken `meta_agent.py`, it crashed before any tool calls. Gen_3 inherited the broken parent state.

**Not a Path D bug** — the litellm-tools transport works (proven by Phase A and Phase D smoke tests, by the gen_1 patch having 1,526 real lines, and by gpt-5.4-mini's gen_2 = 2/10 below). It's the documented "meta-agent breaks working code" variance from §4.2, with worse luck this run.

### 6.2 gpt-5.4-mini 3-gen — completed

| gen | resolved | submitted | accuracy | notes |
|---:|---:|---:|---:|---|
| initial | 0 | 1 | 0.0 | baseline |
| 1 | 0 | 10 | 0.0 | (no useful edits) |
| 2 | 2 | 10 | 0.2 | first productive gen — earlier than approach B's openai (which got 0/10 at gen_2 and didn't break through until gen_3 = 3/10) |
| 3 | 2 | 10 | 0.2 | maintains gen_2 capability |

**Approach D openai 3-gen ≈ approach B openai 3-gen** (both reach 2-3 resolved by gen_3). Approach B's 5/10 peak was at gen_4, outside the 3-gen comparison window. **No regression on the openai side** — approach D works.

### 6.3 Why haiku gen_1 broke and openai gen_1 didn't

The haiku meta-agent at gen_1 wrote `self.log.info(...)` to `meta_agent.py` (assuming a logger). The openai meta-agent at gen_1 didn't make any productive edits at all (similar to approach B's openai gen_1 = 0/10). Different failure modes from different model "personalities":
- Haiku: confidently writes plausible-but-broken code (the audit's PYC §10 already flagged Haiku's "elaborate-but-irrelevant infrastructure" tendency).
- gpt-5.4-mini: cautiously explores, slow to commit to edits.

Either way, approach D works at the transport level. Variance characterization on the meta-agent layer needs ≥3 reruns or 10-gen extension, not a 3-gen single point.

---

## 6.4 Hypothesis check: is approach D semantically equivalent to approach B?

After the haiku 3-gen produced 0/10, four hypotheses were raised and investigated. Results (with file/line evidence):

| H | Hypothesis | Verdict | Evidence |
|---|---|---|---|
| **1** | Tool-result formatting differs | ✅ Symmetric | `litellm/litellm_core_utils/prompt_templates/factory.py:1164-1230 convert_to_anthropic_tool_result` translates OpenAI-style `{"role":"tool","tool_call_id":...,"content":...}` → Anthropic `{"type":"tool_result","tool_use_id":...,"content":...}` content block in a user message. Same shape the SDK adapter sent. |
| **2** | System prompt still injected | ✅ Clean | `grep -niE "system\|prompt\|tooluse" agent/llm_withtools.py` returns empty. The `get_tooluse_prompt` helper is fully deleted; litellm doesn't auto-inject anything when `tools=` is provided. |
| **3** | Schema translation strips fields | ⚠️ Filters but HA-safe | `_map_tool_helper` filters `input_schema` to `AnthropicInputSchema.__annotations__.keys()` = `{type, properties, additionalProperties, required}` (`venv_nat/.../litellm/types/llms/anthropic.py`). HA's bash/editor schemas only use `type`/`properties`/`required` — nothing relevant gets dropped. (Latent issue for richer schemas with root `description`, `$schema`, etc.) |
| **4** | Loop terminates one turn early | ✅ Equivalent | `litellm/litellm_core_utils/core_helpers.py:42 map_finish_reason` maps Anthropic's `tool_use→tool_calls`, `end_turn→stop`, `max_tokens→length`. Loop exit condition `finish != "tool_calls"` is semantically identical to the SDK adapter's `stop_reason != "tool_use"`. |

### 6.4.1 ⚠️ Bonus divergence found: parallel tool calls

Comparing deleted SDK adapter (commit `280a187:agent/llm_withtools_native.py`) vs new approach D code:

```python
# Approach B (SDK adapter) — executed ALL tool_use blocks per turn, no multiple_tool_calls check
for tu in tool_use_blocks:                              # all blocks
    ...

# Approach D (litellm tools=) — restricts to first block when multiple_tool_calls=False (HA upstream behavior)
tool_calls = msg_obj.tool_calls if multiple_tool_calls else msg_obj.tool_calls[:1]
kwargs["parallel_tool_calls"] = False                   # actively suppresses parallel emission
```

**Approach B implicitly allowed parallel tool calls; approach D enforces single-tool-per-turn.** This matches HA's upstream prose-regex behavior (`tool_uses[:1]` at the original `agent/llm_withtools.py:163`), so approach D is *more* baseline-faithful — but diverges from approach B.

**Was this the cause of the haiku gen_1 crash?** No. The gen_1 chat history shows every tool call was issued one-at-a-time in sequential turns (view, view, view, str_replace, …) — the model never batched. The 1,526-line edit set came from many serial turns; the broken `self.log.info(...)` was authored in a single str_replace that completed normally (not truncated mid-call). The crash is genuine meta-agent reasoning variance.

**Conclusion**: approach D is semantically equivalent to approach B on H1, H2, H4, and on H3 for HA's actual tools. The H5 parallel-tool-calls divergence makes approach D *more* HA-faithful, not less. The haiku gen_1 crash is variance, matching the documented "meta-agent breaks working code" pattern (§4.2). With openai 3-gen confirming approach D works (gen_2=gen_3=2/10), the approach is validated end-to-end at the transport level.

### 6.4.2 Six more hypotheses checked (H6-H11) — all clear

After the initial four, six additional hypotheses were raised to rule out subtler semantic divergence. All confirmed clear:

| H | Hypothesis | Verdict | Evidence |
|---|---|---|---|
| **6** | Prose-protocol residue in HA's prompts (instructions still telling the model to emit `<json>`) | ⚠️ Residue exists in `task_agent.py:19-31` BUT for a different purpose | The remaining `<json>{"response": ...}</json>` in `task_agent.py`'s instruction is for the FINAL-ANSWER format extracted by `utils/common.py:extract_jsons` (called from `task_agent.py:37`), not for tool-call parsing. The terminal `<json>{"response": ...}</json>` wrapper my new `chat_with_agent` synthesizes (lines 147-159) preserves this shape exactly, regardless of what the model emitted during the tool loop. **Same residue exists in approach B; not a B-vs-D divergence.** Worth knowing about: HA's design has dual purposes for `<json>` (tool-call protocol AND final-answer wrapper); we removed the first, the second still works. |
| **7** | `should_retry_tool_use` legacy logic causing wasted retries under `tools=` mode | ✅ Deleted | `grep -n "should_retry\|retry" agent/llm_withtools.py` returns nothing. The new loop exits cleanly on `not tool_calls or finish != "tool_calls"` — no retry on `(tool_calls=[], finish='stop')` (model deliberately didn't call a tool). |
| **8** | The message shape we hand litellm doesn't match what litellm expects | ✅ Live-verified | Constructed the exact multi-turn shape `chat_with_agent` sends (`{"role":"assistant","content":"","tool_calls":[{"id","type":"function","function":{"name","arguments"}}]}` + `{"role":"tool","tool_call_id":...,"content":...}`) and round-tripped through `litellm.completion`. Turn 2 returned `finish='stop'` with natural-language text. Even with `assistant.content=None` (Haiku's typical when just tool-calling), the call worked. |
| **9** | Task agent and meta agent take different code paths | ✅ Shared | Both `meta_agent.py:4` and `task_agent.py:2` import `chat_with_agent` from `agent.llm_withtools`. **Difference**: meta_agent calls with `tools_available='all'`, task_agent calls with default `tools_available=[]` (no tools). This is HA upstream design — meta-agent edits task_agent.py to enable tools. Same in B and D. |
| **10** | `parallel_tool_calls=False` causes silent oddities for Anthropic (which doesn't support that param) | ✅ Live-verified | Live `litellm.completion(..., parallel_tool_calls=False)` against haiku-4.5 returned cleanly with `finish='tool_calls'`, `tool_calls=1`. `litellm.drop_params=True` correctly silently drops the unrecognized param. |
| **11** | `tool_choice="auto"` lets model decline to call when prose protocol forced calls | ✅ Equivalent | HA's upstream `get_tooluse_prompt` text said "Use only one tool **(if needed)**" — soft, not forced. The model could already decline to call under prose protocol. `tool_choice="auto"` matches that semantic exactly. (Could switch to `"required"` if we want to force tool use; not done.) |

### 6.4.3 Net conclusion

After 11 hypothesis checks across two rounds, **no semantic difference between approach B and approach D was found** beyond the H5 parallel-tool-calls behavior, which makes approach D *more* HA-upstream-faithful (single tool per turn, matching `tool_uses[:1]` at the original `agent/llm_withtools.py:163`). The haiku gen_1 crash in approach D's 3-gen validation is **genuine meta-agent reasoning variance** — same documented "meta-agent breaks working code" pattern as approach B's 6/10 zero-score gens (§4.2 — gens 4, 5, 6, 7, 9 all 0/10 in approach B's 10-gen run). Approach D's gpt-5.4-mini 3-gen reaching 2/10 at gen_2-3 is on par with approach B's openai trajectory at the same gen count. **Validated end-to-end.**

---

## 7. Held-out test eval (paused at 88/166 on approach B)

Run: `outputs/test_eval_haiku45_g10_166_sdkdispatch/` (paused Apr 30 ~13:30 PDT).

| Metric | Value |
|---|---|
| Tasks completed | **88/166 (53%)** |
| Resolved | **41** |
| Unresolved | 19 |
| Incomplete | 28 (10 agent-side + 18 from manual kills of wedged python tasks + 0 errors) |
| Best gen used | **gen_8** (training acc 0.15, 9/10 small) |
| Patch chain applied | `gen_1 → gen_2 → gen_8` (3 patches stacked on `gen_initial/hyperagents/`) |

**Per-language breakdown**:

| Language | Resolved | Unresolved | Incomplete | Total | Solve % |
|---|---:|---:|---:|---:|---:|
| **java** | **10** | 0 | 4 | 14 | **71%** |
| go | 20 | 7 | 2 | 29 | 69% |
| **rust** | **11** | 4 | 4 | 19 | **58%** |
| **python** | **0** | 8 | 18 | 26 | **0%** |

Haiku **does generalize** — Java, Rust, Go all above 50%. The 0/26 python collapse is the outlier, not the rule. Python tasks also wedge frequently (18/26 incompletes = 69% wedge rate). Likely the patched task_agent's bash loops fight with python's runtime in some way — needs investigation.

**Wedge events**: ~5 python tasks (`hangman`, `transpose`, `go-counting`, `simple-linked-list`, `paasio`, …) stuck for 1-2h each before manual `docker kill`. The harness has no per-task wall-clock timeout — only `max_tool_calls=40` (or 50 in gen_8's patched version) which doesn't bound how long a single tool call takes (e.g., `bash` running pytest forever).

**Status**: paused per user request. Resume with the same launcher line; partial results preserved. The openai test_eval was queued and never started.

---

## 8. Cost (rough)

| Phase | Wall-clock | Approx API cost |
|---|---|---|
| Approach B haiku 10-gen training | ~5h25m total (1h55m gens 1-3 + 3h30m gens 4-10) | ~$10-15 |
| Approach B gpt-5.4-mini 10-gen training | ~7h30m | ~$25-50 (reasoning-medium adds tokens) |
| Approach B haiku test_eval (88/166 tasks) | ~7h actual (paused) | ~$10-15 partial |
| Approach D haiku 3-gen training | ~30m (crashed early) | ~$0.50 |
| Approach D gpt-5.4-mini 3-gen training | in progress | ~$3-5 estimated |
| **Total to date** | **~21h** | **~$50-90** |

Real numbers will be in the LLM_USAGE log lines after each run completes.

---

## 9. Takeaways

1. **The PR 554 0-edit failures were not capability ceilings.** Both Haiku-4.5 and gpt-5.4-mini-medium can drive a productive meta-agent loop once the prose-regex protocol is bypassed (via SDK dispatch OR litellm tools= mode). The audit headline of 1/40 haiku and 0/40 openai underrepresented model capability by 5–9× on small-subset training.
2. **The failure mechanisms differ between haiku and openai.** Haiku is 100% transport (regex misses `<function_calls>...</function_calls>` envelope). gpt-5.4-mini is two stacked failures (wrapper drift in late turns + no reasoning budget through litellm chat-completions). Both addressed by approach B and approach D. See `PYC_ONLY_DIFF_ANALYSIS.md` §3-9, §10 for verbatim chat history evidence.
3. **The meta-agent loop is real but high-variance.** Gen-over-gen score is non-monotonic — the meta-agent breaks working code as often as it improves it. Picking parents by accuracy alone can pick a `gen_initial` (zero baseline) over a `gen_2` (the fix), undoing progress. A simple "always pick best-so-far as parent" heuristic would likely beat the current selector on these runs.
4. **Haiku-4.5 is a stronger meta-agent than gpt-5.4-mini-medium** at this task on this scaffold. Haiku peaks at 9/10 vs 5/10 for gpt-5.4-mini, and finds the productive fix earlier (gen_2 vs gen_4 absolute peak).
5. **Reasoning-medium may not be enough for gpt-5.4-mini's full strength.** Worth re-running with `effort: high` if the test_eval underwhelms.
6. **HA's harness needs a per-task wall-clock timeout.** ~5 python tasks already wedged 1-2h each in the haiku test_eval. That's an HA-side fix (separate from the parser issue).
7. **Approach D (litellm tools=) is the cleanest fix structurally** — fewest LoC, single unified path, stays in HA's transport. But it didn't ship cleanly in 3-gen validation due to meta-agent variance (gen_1 wrote broken Python). Approach B's actual data is what we have to report against PR 554 right now.
8. **Anthropic strict mode is available for Haiku-4.5** but not currently exposed through litellm's OpenAI→Anthropic translation. Worth knowing as a future safety net; not needed for HA's simple bash/editor schemas.

---

## 10. File index

**Approach B artifacts (the production data)**:
- `outputs/generate_audit_haiku45_polyglot_g3_10_sdkdispatch/` — haiku 10-gen training tree
- `outputs/generate_audit_gpt54mini_polyglot_g10_10_sdkdispatch/` — openai 10-gen training tree
- `outputs/test_eval_haiku45_g10_166_sdkdispatch/test_eval_0/` — partial haiku test_eval (88/166 paused)
- `outputs/audit_haiku45_polyglot_g3_10_sdkdispatch.log`, `outputs/audit_gpt54mini_polyglot_g10_10_sdkdispatch.log` — full stdout/stderr streams

**Approach D artifacts (current working tree)**:
- `outputs/generate_audit_haiku45_polyglot_g3_10/` — haiku 3-gen validation (gen_1 over-engineered, gens 2-3 crashed)
- `outputs/generate_audit_gpt54mini_polyglot_g3_10/` — gpt-5.4-mini 3-gen validation (in progress)

**Code in working tree (approach D)**:
- `agent/llm_withtools.py` — single litellm-tools `chat_with_agent`, ~150 LoC including comments
- `agent/llm.py` — model constants (`CLAUDE_HAIKU45_MODEL`, `OPENAI_GPT54MINI_MODEL`); `get_response_from_llm` retained but unused by `chat_with_agent`
- `domains/polyglot/harness.py:120`, `generate_loop.py:588` — env-driven model resolution (`HA_TASK_MODEL`, `HA_META_MODEL`)
- `launch_audit_replication.sh` — `haiku45 | gpt54mini` configs, `--max-gen N`, `--resume <dir>`
- `scripts/test_eval.py` — fixed to read `metadata.json::prev_patch_files+curr_patch_files` and apply patch chain via `model_patch_paths`

**Files deleted from working tree (approach D supersedes B)**:
- `agent/llm_withtools_native.py` — Anthropic SDK adapter (was used by approach B)
- `agent/llm_withtools_native_openai.py` — OpenAI SDK adapter (was used by approach B)

**Companion docs**:
- `PYC_ONLY_DIFF_ANALYSIS.md` — why the audit got 0 productive meta-agent edits (haiku regex mismatch §1-9; openai wrapper-drift + reasoning-budget short-circuit §10)
- `SDK_VS_LITELLM_SUMMARY.md` — the user's prior transport investigation
- `FINDINGS.md` — operational bugs (litellm asyncio cleanup, docker permission denied, pygraphviz, etc.)

**This file**: comprehensive log of all approaches tried; updated as new validation data lands.
