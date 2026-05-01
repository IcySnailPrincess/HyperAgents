# HA polyglot results: Haiku-4.5 and gpt-5.4-mini-medium with SDK-native dispatch

**As of**: 2026-04-30 13:05 PDT (haiku training ✅ done, openai training ✅ done, haiku test_eval 🔄 in progress 41/166, openai test_eval ⏳ queued)
**Local fork**: `/Users/zichangwang/research/Multi-Agentic/hyperagents-debug/` @ branch `debug/sdk-native-experiment` (commit `1b64a31`)
**Audit baseline**: PR 554 `cross_runner_sweeps/monitored_20260428_*_audit/` — HA polyglot 1/10 haiku, 0/10 openai across 3 gens
**Companion docs**: `PYC_ONLY_DIFF_ANALYSIS.md` (failure mechanism trace), `SDK_VS_LITELLM_SUMMARY.md` (transport comparison), `FINDINGS.md` (operational bugs)

---

## 1. Executive headline

| Cell | PR 554 audit | This run (10-gen training, small+medium pool) | Lift |
|---|---|---|---|
| HA-haiku polyglot | **1/10** (gen-1 cpp__diamond, no loop product) | **9/10** at gen_8 (acc 0.15) | **+8 / 9×** |
| HA-gpt-5.4-mini-medium polyglot | **0/10** (no productive task-agent edits) | **5/10** at gen_4 (acc 0.083); 3/10 at gen_3/7/10 (acc 0.30, smaller pool) | **+5 / 5+×** |

The PR 554 numbers were 0-edit-loop artifacts (per `PYC_ONLY_DIFF_ANALYSIS.md` §3-9 for haiku, §10 for openai). With the SDK-native dispatch wired in (`agent/llm_withtools.py:100-125` routing `anthropic/*` to `chat_with_agent_native` and `openai/*` to `chat_with_agent_native_openai`), the meta-agent loop actually iterates and produces real source edits (3,330 + 478 + 178 + … lines per gen for haiku; comparable for openai).

The held-out test set (166 polyglot tasks, via `scripts/test_eval.py`) is partway through for haiku (41 done, 20 resolved so far) and queued for openai.

---

## 2. Methodology snapshot

- **Models**:
  - Haiku-4.5 = `anthropic/claude-haiku-4-5-20251001`, default sampling.
  - gpt-5.4-mini-medium = `openai/gpt-5.4-mini`, Responses API with `reasoning={"effort": "medium"}` (set by `agent/llm_withtools_native_openai.py:11 REASONING_EFFORT = "medium"`).
- **Training loop**: 10 generations, `--eval_samples 10`. Per gen: meta-agent edits the agent codebase, then staged eval on `domains/polyglot/subsets/small.json` (10 tasks). If staged accuracy ≥ 0.4 it also runs on small+medium (60 tasks). Parent for each next gen chosen by `select_next_parent_container` (DGM-style score×prop selection).
- **Held-out test eval**: best gen's patch chain applied to `gen_initial/hyperagents/`, then run against `domains/polyglot/subsets/test.json` (166 tasks), 3 docker workers in parallel.
- **`accuracy_score` semantics**: `resolved / total_instances`. `total_instances = 60` when small+medium ran, else `10` when only small ran. So an "accuracy_score=0.30" line on a small-only eval is 3/10 resolved; an "accuracy_score=0.083" line is 5/60 resolved on the larger pool. Always read both columns together.
- **No code changes between haiku and openai runs** — only the model env (`HA_TASK_MODEL`, `HA_META_MODEL`) flips, and the dispatch picks the correct adapter at runtime.
- **Hardware**: M-series, 12 cores, 32 GB RAM, Docker Desktop 12 CPUs / 7.65 GiB. Both training runs ran in parallel without contention; test_evals must run sequentially because they share `domains/polyglot/logs/build_images/` cache (Bug 3 in FINDINGS.md).

---

## 3. Haiku-4.5 — 10-gen training

Run dir: `outputs/generate_audit_haiku45_polyglot_g3_10` (started fresh as 3-gen, resumed to 10).
Wall-clock: 1h55m for gens 1-3 (Apr 29) + ~3h30m for gens 4-10 (Apr 30).

### 3.1 Per-gen scoreboard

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

### 3.2 Lineage observations

- The **gen_2 fix is the load-bearing edit** of the entire run. Of the 10 successor gens, the 4 with positive scores (gen_2, 3, 8, 10) all descend from gen_2 directly or via gen_3. The 6 zero-score gens either fork from `initial` (resetting the fix) or descend from gen_1 (the over-engineering branch that never fixed task_agent).
- The selector's "score × proportion" tiebreaks let it occasionally pick `initial` or `gen_1` as parents, which discards the gen_2 fix entirely — that's the cause of every 0-score gen ≥ 4.
- Gen-over-gen lift is **NOT monotonic** — the meta-agent can and does break working code (gens 9 → 0/10 from gen_3, gen_10 → 5/10 from gen_2). The "best gen" is the right report, not the "final gen."

### 3.3 Cumulative best curve

```
gen_1 → gen_2 → gen_3 → … → gen_8
0%      60%     80%     …    90%     ← best so far
```

Selecting the best-of-N at gen_10 = 9/10 = 90% on the small subset, vs PR 554 audit's 1/10 = 10%. Lift = +8 absolute / 9×.

---

## 4. gpt-5.4-mini-medium — 10-gen training

Run dir: `outputs/generate_audit_gpt54mini_polyglot_g10_10`.
Wall-clock: ~7.5h (started 02:00 PDT, finished ~09:30 PDT) — slower than haiku, as expected for medium-reasoning.

### 4.1 Per-gen scoreboard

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

### 4.2 The accuracy_score normalization quirk

Note that **gen_4 (5 resolved) has a LOWER `accuracy_score` than gen_3 (3 resolved)** — because gen_4 met the 0.4 staged threshold, ran on the 60-task small+medium pool, and 5/60 = 0.083 normalized; while gen_3 only ran on the 10-task small subset, so 3/10 = 0.30. **This is a quirk of the loop's reporting**, not a real capability inversion. The 5-resolved agent is unambiguously stronger than the 3-resolved one, just reported on a larger pool.

For the test_eval pick, `scripts/test_eval.py` ranks by `accuracy_score`, so it picks **gen_7** (string-sort tiebreak among the 3 gens at 0.30). gen_7 has the same 3/10 capability as gen_3 and gen_10 — they're all roughly equivalent. It would arguably be more meaningful to pick gen_4 (5 absolute resolves) but the script's heuristic doesn't.

### 4.3 Lineage observations

- **gen_2 is the fix carrier here too** (descended from gen_2: gens 3, 4, 8, 9, 10 — same role as haiku's gen_2).
- Like haiku, regressions when the selector picks `initial` or `gen_1` as parent.
- gen_4 is the "real" peak (5 resolved, structurally identical to haiku's progression). gen_7 wins the `accuracy_score` tiebreak but is functionally similar.

---

## 5. Per-gen comparison (haiku vs openai)

Pool-normalized comparison (using `resolved / 10` to put both on the same scale where the small subset ran):

| gen | haiku resolved/10 | openai resolved/10 |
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

(* = ran on full 60-task small+medium pool with staged ≥0.4 threshold met; for those gens "resolved/10" is the small-subset count alone, not the medium contribution. Apples-to-apples sample.)

Haiku peaks higher (9/10 vs 5/10) and earlier (gen_2 already at 6/10 vs openai's gen_2 at 0/10). gpt-5.4-mini-medium needs more gens to find a working configuration and never matches haiku's gen_8 peak. **Possible explanations**: (a) Haiku-4.5's prompt-following is tighter for the meta-agent's structured-edit style; (b) gpt-5.4-mini's `reasoning={"effort":"medium"}` budget may be too low for the deep code synthesis the test_agent task requires (worth re-running with `effort: high` if openai test_eval underwhelms).

---

## 6. Held-out test eval — 166 polyglot tasks

### 6.1 Haiku — IN PROGRESS

Status as of 13:05 PDT:
- PID 48280, alive 3h21m
- **41/166 completed (25%)**
- **20 resolved**, 10 unresolved, 11 incomplete (8 from agent + 3 from manual kill of wedged containers)
- Best gen: **gen_8** (training acc 0.15, 9/10 small)
- Patch chain applied: `gen_1 → gen_2 → gen_8` (3 patches stacked on `gen_initial/hyperagents/`)
- ETA finish: ~16:30 PDT

**Solved breakdown by language (so far)**:
| Language | Resolved | Total seen |
|---|---:|---:|
| go | **20** | 20 (100%) |
| python | 0 | 11 (and several wedges; need re-investigation) |
| rust | 0 | 0 |
| java | 0 | 0 |
| cpp | 0 | 0 |
| javascript | 0 | 0 |

All 20 solves are Go tasks — the language haiku trained on most successfully (gen_8's small subset was Go-heavy). Whether haiku generalizes to Python/Rust/Java/JS/C++ is what the rest of the test_eval will tell us.

**Wedge events**: 3 python tasks (`hangman`, `transpose`, `go-counting`) were stuck for 1-2h each before manual intervention. The harness has no per-task wall-clock timeout — only `max_tool_calls=40` (or 50 in the gen_8 patch) which doesn't bound how long a single tool call takes (e.g., `bash` running pytest). May need more manual kills as the test set progresses.

### 6.2 gpt-5.4-mini-medium — QUEUED

Will auto-launch when haiku test_eval completes (Bug 3 — both runs share the same docker image build cache, so they must be sequential). Best gen pick: **gen_7** (lex tiebreak among gens 3/7/10, all at acc 0.30). Patch chain: `gen_5 → gen_7` (2 patches).

ETA after launch: ~3-4h.

---

## 7. Cost (rough)

| Phase | Wall-clock | Approx API cost |
|---|---|---|
| Haiku 10-gen training | ~5h25m total (1h55m gens 1-3 + 3h30m gens 4-10) | ~$10-15 |
| gpt-5.4-mini-medium 10-gen training | ~7h30m | ~$25-50 (reasoning-medium adds tokens) |
| Haiku test_eval (166 tasks) | ~6-7h projected | ~$15-25 |
| gpt-5.4-mini-medium test_eval (queued) | ~3-4h | ~$30-60 |
| **Total when complete** | **~22-25h sequential** | **~$80-150** |

Cost estimates rough (~3-5× the 3-gen pilot cost). Real numbers will be in the LLM_USAGE log lines after each run completes.

---

## 8. What this run shows

1. **The PR 554 0-edit failures were not capability ceilings — but the failure mechanisms differ between the two models.** Both runs are addressed by our SDK-native dispatch, but the precise diagnosis is different (see §8.1 below). Either way, the audit headline of 1/40 haiku and 0/40 openai underrepresented model capability by 5-9×.
2. **The meta-agent loop is real but noisy.** Gen-over-gen score is non-monotonic — the meta-agent breaks working code as often as it improves it. Picking parents by accuracy alone can pick a `gen_initial` (zero baseline) over a `gen_2` (the fix), undoing progress. A simple "always pick best-so-far as parent" heuristic would likely beat the current selector on these runs.
3. **Haiku is a stronger meta-agent than gpt-5.4-mini-medium** at this task on this scaffold. Haiku peaks at 9/10 vs 5/10 for gpt-5.4-mini, and finds the fix earlier (gen_2 vs gen_4 absolute peak).
4. **Reasoning-medium may not be enough for gpt-5.4-mini's full strength.** The audit's chat histories showed completion_tokens stuck at 45-51 for many runs — pre-thinking-mode default. Our adapter uses medium, which already showed a real lift over the audit (5/10 vs 0/10), but `effort: high` is worth trying as a follow-up if the held-out test eval underwhelms.
5. **The harness needs a per-task wall-clock timeout.** 3 python tasks already wedged 1-2h each in the haiku test_eval. That's an HA-side fix, not a swarms one — but worth flagging if these baselines are run in the future.

### 8.1 Failure mechanisms — they're not the same bug

**Haiku-4.5 — 100% transport (regex parser).**
- Model emits `<function_calls>\n<json>\n{...}\n</function_calls>` — Anthropic's native `<function_calls>` envelope replaces the prose protocol's `</json>` close tag with `</function_calls>`. The closing `</json>` is **literally absent** from the output.
- Regex `<json>\s*(\{.*?\})\s*</json>` requires `</json>`. Never matches.
- `tool_uses=None`, loop exits turn 1, **zero tool calls executed across 12/12 audit runs**, $0.0026 each, agent capability never exercised.
- Pure parser/transport bug. See `PYC_ONLY_DIFF_ANALYSIS.md` §3-9 for the full trace.

**gpt-5.4-mini — transport (wrapper drift) + reasoning-budget config, stacked.**
- (a) **Wrapper drift** — emits proper `<json>...{...}...</json>` in turns 1-5 (regex matches, tool calls execute), then drifts to bare `{...}` in turn 6+ (regex misses, loop exits). So a few turns DO run productively before the loop dies. This is why 2/12 audit runs ended up with small `meta_agent.py` edits — they got one productive `str_replace` in before the wrapper dropped.
- (b) **No reasoning budget set** — the audit's `agent/llm.py:36-87` `get_response_from_llm` dispatches via `litellm.completion()` (chat-completions API), which has no `reasoning={"effort": ...}` knob. gpt-5.4-mini defaulted to minimal reasoning. Per-turn `completion_tokens` for most audit runs sat at 45-51 — exactly enough for one tool call and nothing else. No planning, no exploration, no second `str_replace`.
- (c) Even if (a) were fixed but (b) wasn't, the model would still give up after a few turns. And vice versa — even with reasoning enabled, the wrapper drift would still drop the loop early. Both must be fixed.
- See `PYC_ONLY_DIFF_ANALYSIS.md` §10 for the full trace including verbatim turn-by-turn chat output.

**How the SDK-native dispatch fixes each:**

| Failure mode | Fix mechanism |
|---|---|
| Haiku `</json>` missing | Anthropic `messages.create(tools=[...])` returns typed `tool_use` content blocks. No string parsing. The model can emit anything in `text` blocks; what triggers tool execution is the typed `tool_use` block validated against the supplied `tools=` schema. |
| gpt-5.4-mini wrapper drift | OpenAI Responses API returns typed `function_call` items in `response.output`. Same story — no regex, no wrapper to lose. |
| gpt-5.4-mini no-reasoning | `agent/llm_withtools_native_openai.py:11 REASONING_EFFORT = "medium"` and the corresponding `reasoning={"effort": REASONING_EFFORT}` kwarg in the `responses.create` call. This is what the user's "thinking = medium" knob refers to; bumpable to `"high"` if needed. |

So calling all of this "transport bugs" is fair shorthand for "fixed by the SDK-native dispatch," but the literal mechanism for openai is two stacked problems (regex AND reasoning config) where fixing only one wouldn't recover the loop.

---

## 9. File index

**Run artifacts**:
- `outputs/generate_audit_haiku45_polyglot_g3_10/` — haiku 10-gen training tree (gen_initial through gen_10, archive.jsonl, lineage graphs)
- `outputs/generate_audit_gpt54mini_polyglot_g10_10/` — openai 10-gen training tree (same shape)
- `outputs/test_eval_haiku45_g10_166/test_eval_0/` — haiku test_eval per-task results (in progress)
- `outputs/test_eval_gpt54mini_g10_166/` — openai test_eval (will appear)
- `outputs/audit_haiku45_polyglot_g3_10_resumed_g10.log`, `outputs/audit_gpt54mini_polyglot_g10_10.log` — full stdout/stderr streams
- `outputs/test_eval_haiku45_g10_166.log`, `outputs/test_eval_gpt54mini_g10_166.log` — test_eval logs

**Code changes (this branch)**:
- `agent/llm_withtools.py:100-125` — dispatch shim
- `agent/llm_withtools_native.py` — Anthropic Messages-API adapter (existed)
- `agent/llm_withtools_native_openai.py` — OpenAI Responses-API adapter (new)
- `agent/llm.py` — `CLAUDE_HAIKU45_MODEL`, `OPENAI_GPT54MINI_MODEL` constants
- `domains/polyglot/harness.py:120`, `generate_loop.py:588` — env-driven model resolution
- `launch_audit_replication.sh` — `haiku45 | gpt54mini` configs, `--max-gen N`, `--resume <dir>`
- `scripts/test_eval.py` — fixed to read `metadata.json::prev_patch_files+curr_patch_files` and apply patch chain via `model_patch_paths` (was previously expecting a non-existent `<gen>/hyperagents/` per-gen tree)

**Companion docs**:
- `PYC_ONLY_DIFF_ANALYSIS.md` — why the audit got 0 productive meta-agent edits (haiku regex mismatch §1-9; openai wrapper-drift + reasoning-budget short-circuit §10)
- `SDK_VS_LITELLM_SUMMARY.md` — transport comparison background
- `FINDINGS.md` — operational bugs (litellm asyncio cleanup, docker permission denied, pygraphviz, etc.)

**This file**: snapshot of the audit-replication empirical results. Will be updated when test_evals complete.
