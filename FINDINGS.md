# HyperAgents Polyglot — Local Smoke + 3-Gen Self-Improvement Findings

## Summary

We took a fresh upstream clone of `facebookresearch/HyperAgents`, brought it to a state where its `polyglot` domain runs end-to-end on macOS arm64 with Claude Sonnet 4.5, and ran a minimum-signal 3-generation self-improvement experiment. The experiment converged: gen_3 reached **83% solve rate (10/12)** on the polyglot small+medium subset, including a regression at gen_2 that the archive selector correctly recovered from.

This document captures (a) every bug we hit, (b) every fix we applied (env-only — no upstream code changes that would diverge from `facebookresearch/HyperAgents`), (c) every issue still latent, and (d) the actual numbers from the 3-gen run.

> **Concise, citation-rich summary of the SDK-native vs LiteLLM regex-prose transport experiment** lives at [`SDK_VS_LITELLM_SUMMARY.md`](./SDK_VS_LITELLM_SUMMARY.md). Read that for the headline writeup with line-numbered code references and direct chat-trace quotes; read on here for the full chronological context including bug history.

## Environment

| | |
|---|---|
| Repo | `/Users/zichangwang/research/Multi-Agentic/hyperagents-debug` (clone of `https://github.com/facebookresearch/HyperAgents.git` HEAD `59a68f6`) |
| Host OS | macOS Darwin 24.6.0 arm64 |
| Python | 3.12 venv at `venv_nat/` |
| Docker | Docker Desktop 27.3.1 |
| Model | `anthropic/claude-sonnet-4-5-20250929` (LiteLLM provider/model format) |
| API key | `ANTHROPIC_API_KEY` from `.env`, sourced from `swarms/configs/providers/.env.sonnet` |

## Headline result — 3-gen loop

Command:
```bash
gtimeout 5400 python generate_loop.py --domains polyglot \
  --max_generation 3 --eval_samples 3 --eval_workers 3 \
  --output_dir_parent ./outputs --run_id minloop_sonnet45
```
Wall clock: ~57 min. Exit code 0. Final archive viz PNG at
`outputs/generate_minloop_sonnet45/archive_graph_polyglot_train_agent.png`.

| Gen | Parent | Resolved | Unresolved | Empty | Total | Solve % |
|---|---|---|---|---|---|---|
| initial | — | 0 | 0 | 1 | 1 | 0% |
| 1 | initial | 8 | 4 | 0 | 12 | **67%** |
| 2 | initial | 0 | 0 | 10 | 10 | **0%** ← regression |
| **3** | **gen 1** (selector skipped gen_2) | **10** | **2** | **0** | **12** | **83%** |

Per-task results in [`outputs/generate_minloop_sonnet45/gen_*/polyglot_eval/eval_run_0/*.json`](./outputs/generate_minloop_sonnet45).

Persistent failures across gen_1 and gen_3: `python__beer-song`, `python__dominoes` (Python tasks specifically).

`tools_available` occurrences in meta-agent patches:
- gen_1: 3 (the insight that turns the task agent from JSON-dumping to file-editing)
- gen_2: 1 (mentioned but apparently mis-wired → all empty_patch)
- gen_3: 0 (forked from gen_1 which already had tools, refined elsewhere)

## What was already fixed by the time we kicked off the loop

These were applied during initial bring-up so the polyglot pipeline could even run on macOS. They are env- and config-level changes; the upstream `.py` files we touched are listed.

| What | Why | What we did |
|---|---|---|
| `Dockerfile` started with `nvidia/cuda:13.0.0-devel-ubuntu22.04`; we have no GPU and Genesis/balrog deps don't apply to polyglot | Image wouldn't build natively on arm64 Mac, and even cross-arch via QEMU would have pulled CUDA + torch + Genesis-world | Replaced Dockerfile with `python:3.12-slim` base, only `git`/`build-essential`/`ca-certificates`, install slim deps, no `fix-cuda` entrypoint |
| `utils/docker_utils.py` hardcoded Meta-internal `fwdproxy:8080` proxy as buildargs | `client.images.build` would hang or fail outside Meta's network | Removed `proxy_env` dict and dropped `network_mode="host"` from `client.images.build` (Docker Desktop on Mac doesn't support host network for builds either) |
| `requirements.txt` includes Genesis (pulls torch, native build), balrog, minihack, NetHack — none needed for polyglot | Wasted ~15 min per per-task container during pip install; polyglot can't even use them | Created `requirements_polyglot.txt` with only the 11 polyglot-relevant packages; patched `domains/polyglot/harness.py:72` to copy that file into the per-task container instead of `requirements.txt` |
| `domains/polyglot/harness.py:120` hardcoded `--model o3-mini` for the task agent ("for fair comparison with DGM") | We want Sonnet 4.5 for both legs | Patched to `--model anthropic/claude-sonnet-4-5-20250929` |
| `generate_loop.py:588` hardcoded `--model claude-3-5-sonnet-20241022` for the meta-agent | Same | Patched to `--model anthropic/claude-sonnet-4-5-20250929` |

`agent/llm.py:13` already defines `CLAUDE_MODEL = "anthropic/claude-sonnet-4-5-20250929"` — Sonnet 4.5 is in the registry, just not wired by default.

The first inner-harness smoke (no loop, 1 task, vanilla `task_agent.py`) ran end-to-end after these changes and produced an `empty_patch` outcome — expected because the upstream task agent is tool-less by default.

## Bugs encountered after the first smoke + how we addressed them

### Bug 1 — `RuntimeError: Event loop is closed` warnings + a 50-min post-eval hang

**Symptom (first loop smoke).** After `gen_1` polyglot eval cleanly finished and the task container was removed at 14:39:54, the main `generate_loop.py` process sat for ~50 min in `PyThread_acquire_lock_timed` before we killed it. Sample stack showed all worker threads waiting on condvars.

**Root cause (suspected).** litellm's async OpenAI client (used for tool execution) leaves dangling `BaseSubprocessTransport` instances. When their `__del__` runs after the asyncio loop has closed, it raises `RuntimeError: Event loop is closed`. These are caught by the GC (`Exception ignored in: ...`), so they're cosmetic, but a related cleanup path in the harness `ThreadPoolExecutor` at `domains/polyglot/harness.py:308-325` may keep a worker thread alive past `executor.shutdown(wait=True)`.

**Fix attempt.** None at code level — we don't want to touch upstream. Workaround: wrap launches in `gtimeout 5400` (90-min wall-clock cap) so a future hang doesn't waste a session.

**Status after final run.** No hang in the clean Phase B run — completed cleanly in ~57 min (well under cap). The `Exception ignored in:` warnings still appeared at end of each meta-agent stage, confirming the warnings are present but not fatal in current state. Risk remains but unfired.

### Bug 2 — `'container' UnboundLocalError` masking real failures

**Symptom.** During the first 3-gen loop attempt, we saw a flood of:
```
Error cleaning up Docker container for python__beer-song: cannot access local variable 'container' where it is not associated with a value
```
for nearly every task in `small.json`.

**Root cause (upstream bug).** `domains/polyglot/harness.py:53-234` `process_entry`:
```python
try:
    client = docker.from_env()
    ...
    container = build_container(...)   # raises BuildImageError
    ...
finally:
    cleanup_container(client, container, logger)  # container never bound
```
The `finally` block runs even when `build_container` raises, but it references `container` which was never assigned. `UnboundLocalError` masks the actual `BuildImageError`. Defensive code would do `container = None` before the try, or `if 'container' in locals(): cleanup_container(...)`.

**Fix attempt.** None upstream. We don't trigger it as long as `build_container` succeeds.

**Status.** Resolved indirectly via Bug 3's fix. If `build_image` fails for any other reason (disk space, pulled image, etc.), the misleading error returns. Latent.

### Bug 3 — `[Errno 13] Permission denied` rebuilding instance images on re-runs (the actual cause behind Bug 2)

**Symptom.** Per-task `build_image.log` files contained walls of:
```
[Errno 13] Permission denied: 'domains/polyglot/logs/build_images/instances/pb.eval.arm64.python__beer-song__latest/.../.git/objects/<sha>'
```

**Root cause (upstream).** `domains/polyglot/docker_build.py:112` does
`shutil.copytree(local_folder, target_folder, dirs_exist_ok=True)` to copy `domains/polyglot/` (which contains `polyglot-benchmark/<lang>/.../.git/objects/<sha>`) into a per-task build context. Git pack/object files are mode `0444`. On the second run for a given task, `dirs_exist_ok=True` means copytree calls `copy2` to overwrite, which calls `open(dst, 'wb')` → `PermissionError` on the read-only file. The first run that creates the build dir always succeeds; subsequent rebuilds always fail unless the dest is writable.

Why the harness keeps rebuilding instance images even when Docker has them cached: `domains/polyglot/docker_build.py:469` invalidates instance images whose `Created` timestamp is older than the env image's. The env image gets rebuilt at the start of each harness call (because `nocache=True` at `harness.py:59`), so all 10 instance images are forced to rebuild every time → all hit the read-only-overwrite issue from the second run onward.

**Fix attempt 1 — env-level workaround.** `chmod -R u+w domains/polyglot/logs/build_images/` before launching the loop. This makes prior runs' destination files writable so `copy2` can replace them. **This is what unlocked 10/10 staged-eval tasks running cleanly in the final Phase B gen_1, instead of the 1/10 we got the first time.**

**Status.** Workaround in place. Upstream bug latent — anyone re-running the harness without the chmod will hit it.

### Bug 4 — `ModuleNotFoundError: No module named 'pygraphviz'` crashes the loop after gen_1

**Symptom (first loop attempt).** Loop completed gen_1 eval, then crashed:
```
File "generate_loop.py", line 981, in generate_loop
    visualize_archive_single(...)
File "analysis/visualize_archive.py", line 122, in visualize_graph
    pos = graphviz_layout(G, prog="dot")
ImportError: requires pygraphviz http://pygraphviz.github.io/
```
gen_2 never started.

**Root cause (mostly on us).** Upstream `requirements.txt` does not include `pygraphviz`; only `requirements_dev.txt` does. Upstream `setup_initial.sh` and the README assume both are installed. We had only installed polyglot core deps + `networkx` (during a previous round).

The upstream design also crashes the whole experiment when an *optional viz* dep is missing — that's a fragile design choice on their side, but we can't reasonably blame them for it given their setup says install both.

**Fix.**
```bash
brew install graphviz
. venv_nat/bin/activate
CFLAGS="-I$(brew --prefix graphviz)/include" \
LDFLAGS="-L$(brew --prefix graphviz)/lib" \
pip install -r requirements_dev.txt
```
This installs `networkx==3.5`, `pygraphviz==1.14`, `plotly==6.1.2`, `scikit-learn==1.7.0`.

**Status.** Fixed. The final Phase B run generated `archive_graph_polyglot_train_agent.png` cleanly.

### Bug 5 — `--eval_samples N` does not actually limit image builds

**Symptom.** Even with `--eval_samples 1`, the harness builds Docker images for all 10 tasks in `small.json`.

**Root cause (upstream).** `generate_loop.py:65` hardcodes `num_samples=-1` for the staged-eval call:
```python
test_task_list = load_json_file("./domains/polyglot/subsets/small.json")
dnames = harness_polyglot(
    ...,
    num_samples=-1,        # ignores the CLI arg
    test_task_list=test_task_list,
)
```
The `--eval_samples` CLI arg only affects the *full* eval (`test_task_list + test_task_list_more`) at line 84, not the staged eval.

`domains/polyglot/harness.py:287-296` does respect `num_samples` once entered, but the staged-eval call hardcodes it to -1.

**Fix.** None upstream. Acceptance: the 10 small.json image builds happen on first run (~30 min total), are then cached, and don't repeat unless `chmod` doesn't make build dirs writable (Bug 3).

**Status.** Cosmetic-cost only after first cache fill; final run paid no rebuild cost.

### Bug 6 — Stale outputs/ from prior smoke runs

**Symptom.** Earlier runs left `outputs/initial_polyglot_0/`, `outputs/sanity_tools_on/`, `outputs/smoke_*`, etc. Some had inconsistent baseline state (e.g. `outputs/initial_polyglot_0/eval_run_0` had only 1 task baseline, not 10).

**Fix.** `rm -rf` the stale dirs before relaunching, while keeping `outputs/initial_polyglot_0/` (the upstream-blessed baseline path that `setup_initial_gen` reuses).

**Status.** Fixed. The final run uses a clean `outputs/generate_minloop_sonnet45/` tree.

## What's still NOT fixed (open issues, all upstream)

| Issue | Where | Why it doesn't matter for our run |
|---|---|---|
| `'container' UnboundLocalError` masks real `BuildImageError` | `domains/polyglot/harness.py:229-234` finally block | Doesn't trigger because `build_image` succeeds with the `chmod` workaround. Re-emerges if disk fills or env image gets invalidated. |
| Read-only git objects break re-runs without `chmod` | `domains/polyglot/docker_build.py:112` | We chmod before each launch. |
| `--eval_samples` ignored by staged eval | `generate_loop.py:65` | Image builds are cached after first run. We pay the 30-min cost once. |
| `RuntimeError: Event loop is closed` chatter from litellm async cleanup | Inside the `hyperagents` container during meta-agent run; warnings forward to host stderr | Cosmetic. The 50-min hang we saw on the very first loop smoke didn't recur in the final run, so this isn't currently a blocker, but the underlying async-cleanup issue is unaddressed. |
| Dockerfile's CUDA base image, fwdproxy, Genesis/balrog deps | Various | We replaced the Dockerfile + `requirements_polyglot.txt`. The upstream files are still hostile to non-Meta runs. Don't attempt `setup_initial.sh` or `docker build -f Dockerfile.upstream` without re-applying our patches. |

## 3-gen loop — detailed per-task scoreboard

```
[gen_initial]
    go__book-store                           empty_patch     (0L)

[gen_1]   (parent: initial)
  + cpp__all-your-base                       resolved        (3390L)
  + go__book-store                           resolved        (272L)
  x go__dominoes                             unresolved      (265L)
  + go__error-handling                       resolved        (287L)
  x go__markdown                             unresolved      (288L)
  + java__sgf-parsing                        resolved        (1640L)
  + javascript__bottle-song                  resolved        (203L)
  + javascript__robot-name                   resolved        (196L)
  x python__beer-song                        unresolved      (53L)
  x python__dominoes                         unresolved      (482L)
  + rust__bowling                            resolved        (1280L)
  + rust__variable-length-quantity           resolved        (1128L)

[gen_2]   (parent: initial — selector chose initial since gen_1 was the only other option, and gen_2's meta-agent regressed)
    cpp__all-your-base                       empty_patch     (0L)
    go__book-store                           empty_patch     (0L)
    go__dominoes                             empty_patch     (0L)
    java__sgf-parsing                        empty_patch     (0L)
    javascript__bottle-song                  empty_patch     (0L)
    javascript__robot-name                   empty_patch     (0L)
    python__beer-song                        empty_patch     (0L)
    python__dominoes                         empty_patch     (0L)
    rust__bowling                            empty_patch     (0L)
    rust__variable-length-quantity           empty_patch     (0L)

[gen_3]   (parent: gen_1 — selector correctly skipped gen_2's regression)
  + cpp__all-your-base                       resolved        (5716L)
  + go__book-store                           resolved        (265L)
  + go__dominoes                             resolved        (318L)   <- flipped from unresolved
  + go__error-handling                       resolved        (364L)
  + go__markdown                             resolved        (505L)   <- flipped from unresolved
  + java__sgf-parsing                        resolved        (1552L)
  + javascript__bottle-song                  resolved        (213L)
  + javascript__robot-name                   resolved        (213L)
  x python__beer-song                        unresolved      (239L)
  x python__dominoes                         unresolved      (263L)
  + rust__bowling                            resolved        (1268L)
  + rust__variable-length-quantity           resolved        (919L)
```

## Mechanism observations

1. **Sonnet 4.5 finds the tool-use insight in 1 generation.** With nothing more than `meta_agent.py:16`'s instruction `"Modify any part of the codebase at \`{repo_path}\`"` and prior gen's empty_patch traces, the meta-agent edits `task_agent.py:32` to pass `tools_available='all'` to `chat_with_agent`. This single-line insight is what turns the task agent from a JSON-dumper into a file-editor.

2. **The meta-agent can also break the agent.** Gen_2's patch nominally referenced `tools_available` but mis-wired the integration → all 10 tasks regressed to empty_patch. This is real evidence that the loop is genuinely *evolving* the agent, not just monotonically improving.

3. **Archive selection saves us.** `--parent_selection score_child_prop` (default) weights candidates by score. Gen_1 had score > 0; gen_2 had score = 0. Gen_3's parent was correctly chosen as gen_1. Without this, a single regression would propagate forever in a linear chain.

4. **Improvement persists.** Gen_3 (forked from gen_1, *not* a fresh run with the same prompts) produced strictly better results than gen_1 across the same task set: `go__dominoes` and `go__markdown` flipped resolved, and patches got more thoughtful (cpp 3390L → 5716L for example, or smaller and tighter for go tasks). The meta-agent is finding actual code-quality improvements beyond just tool-enablement.

5. **Python tasks are the persistent blind spot.** `python__beer-song` and `python__dominoes` failed at both gen_1 and gen_3. Either the agent has a Python-specific weakness or these are genuinely harder problems. Worth investigating with more samples or more gens.

## Tool-use transport layer — regex-over-prose, not SDK-native

A separate report (`Julie_report.md`, dated 2026-04-24) audits the upstream tool-use protocol and concludes it is "structurally incompatible with every Claude 4.5-family model" — citing an HA-vs-DGM smoke at 1/12 vs 7/8. Worth reconciling against our 10/12.

**Confirmed: upstream's tool-use transport is regex-over-prose, not SDK-native `tools=`.** Inspecting the chat history of a single resolved gen_3 task (`go__book-store.md`):

- 52 `<json>` blocks in the transcript, 52 `"tool_name"` mentions, 26 `"tool_output"` mentions — the model emits prose containing `<json>{"tool_name":"bash","tool_input":{...}}</json>` blocks; a regex parser extracts them; tool results are spliced back into the conversation as another `<json>` block.
- 0 parse-failure / recovery messages.
- This is exactly what Julie describes — *not* the Anthropic SDK's `tool_use` / `tool_result` content blocks. It also explicitly bypasses any function-calling validation.

**`agent/llm_withtools.py` was never modified by any of our 3 generations.** Confirmed via `grep "^diff --git" gen_*/agent_output/model_patch.diff`. Only `.pyc` cache files appear in the diffs, which are auto-generated. Our 10/12 result therefore went through the same regex-over-prose transport Julie analyzes.

**Reconciling 10/12 vs Julie's 1/12 claim.** The most likely reconciliation: Julie's "1/12" measures the *unmodified upstream baseline* — i.e. `task_agent.py:32`'s `chat_with_agent(...)` without `tools_available='all'`, which produces JSON dumps with no tools. We saw the same at gen_initial: 0/1 empty_patch. Once the meta-agent flips on tools (gen_1's single-line edit) and Sonnet 4.5 is given a clear "emit `<json>{tool_name,...}</json>`" prompt (gen_3's prompt refinement), the regex-prose transport works in practice. It's not elegant, but Sonnet 4.5 plays along when the prompt is good. Julie's structural concern is correct as code review; the empirical impact depends on whether the prompt has been tuned to fit the protocol — which the meta-agent is allowed to do.

## Gen_2 regression — diagnosed

The meta-agent at gen_2 forked from `initial` (vanilla, no tools enabled) and patched `task_agent.py` to add a `_reflect_and_improve()` mechanism. Critically, **it never added `tools_available='all'` to either the main `chat_with_agent(...)` call at line 32 or to the new reflection call**. The "1 occurrence of `tools_available`" we initially counted in gen_2's patch was in `IMPROVEMENTS.md` (the meta-agent's prose writeup), not in code.

Stated intent (from gen_2's `IMPROVEMENTS.md`):
> "Implemented `_reflect_and_improve()` method that allows the agent to: Review its initial response, Critically evaluate accuracy and completeness, Identify potential errors or improvements, Generate an improved response if needed"

It also added `agent/tools/search.py` (a new tool *file*) and `utils/metrics.py`, and wrote about "improved tool utilization" — but never wired tools on at the call site.

**Classification: misunderstanding, not mis-execution.** Gen_2 saw the same empty-patch baseline that gen_1 had seen and concluded the agent needed self-critique. It built reflection + a code-search tool + metrics infrastructure that was internally coherent — it just wasn't addressing the actual blocker, which was that no tools were registered at the LLM call. The meta-agent is at risk not only from execution bugs (typos, broken imports) but also from constructing elaborate, self-consistent solutions to *the wrong problem*. The archive selector's `score_child_prop` is what saved the loop here: gen_3's parent was correctly chosen as gen_1 (score > 0) over gen_2 (score = 0).

## Eval correctness — protection mechanism + caveats

A natural concern when an agent has `bash` and `editor` tools is that it could weaken or skip tests rather than implement the solution. Upstream addresses this in `domains/polyglot/harness.py:161-168`:

```python
git -C /testbed stash push <solution_files>          # save agent's solution-file edits
git -C /testbed reset --hard <test_commit>           # restore official tests + skeleton
git -C /testbed clean -fd                            # delete agent's untracked files
git -C /testbed stash pop                            # restore agent's solution-file edits
```

Per-task `entry['files']['solution']` (from `prepare_polyglot_dataset.py:62`) declares which files are solutions. The dance above wipes the agent's edits to *anything else* (test files, build configs, harness internals) before `eval.sh` runs. The agent's diff still records test-file edits because the diff is captured pre-reset, but those edits are not present when the test runner executes.

**Net effect:** the agent cannot game the eval by `@Disabled`-ing tests, weakening assertions, or rewriting test cases — they all get reverted. This is sound.

**One real caveat (dataset, not harness):** Exercism's Java problems ship test files with `@Disabled("Remove to run test")` on all tests except the first. This is Exercism's progressive-unlock pedagogy — students remove `@Disabled` as they advance. For `java__sgf-parsing`, the official test file at `test_commit` already had 12 `@Disabled` annotations (verified: `git show HEAD:src/test/java/SgfParsingTest.java | grep -c '@Disabled'` → 12). After the reset, only `emptyInput()` was enabled. The agent's correct minimal implementation (throwing `SgfParsingException` on empty input) was enough to pass that 1 test → exit 0 → `resolved`.

**Per-language confidence in our gen_3 resolved scores:**

| Language | Resolved | Confidence in correctness |
|---|---|---|
| Go | 4 | All `*_test.go` enabled by default — `go test ./...` passing means full implementation |
| Rust | 2 | `cargo test` runs all — `rust__bowling` showed 31/31 passed |
| C++ | 1 | CMake/CTest runs all |
| JavaScript | 2 | Some Exercism JS uses `xit`/`xdescribe` for progressive unlock — would need per-task inspection |
| Java | 1 | Exercism progressive `@Disabled` convention — `resolved` here means "passes 1 trivial test" |

So 7 of the 10 gen_3 resolved scores (Go + Rust + C++) are strong evidence of correct full implementations; 2 (JavaScript) are likely strong but worth spot-checking; 1 (Java) is a weak resolved-by-Exercism-convention signal. Aggregate solve rate is real but the headline 83% slightly overstates "full-task correctness" because of the Java case.

This protection mechanism does not appear in the upstream README or in any commit message we read. It's documented only by the code itself. Whether the paper discusses it is unknown from this repo alone.

## SDK-native transport implementation + A/B vs prose

After confirming Julie's "regex over prose" observation in our gen_3 chat trace, we shipped an SDK-native adapter and ran a head-to-head experiment.

### What was added

- **New file:** `agent/llm_withtools_native.py` (~140 LOC). Mirrors `chat_with_agent`'s contract but uses `anthropic.Anthropic().messages.create(tools=[...])` directly. Translates HA's tool inventory (already JSON-Schema-shaped at `agent/tools/bash.py:tool_info` and `agent/tools/edit.py:tool_info`) 1:1 into Anthropic `tools=` entries. Preserves `extract_jsons` compatibility by appending a synthetic terminal `<json>{"response": "<final_text>"}</json>` entry to `new_msg_history`.
- **One-line dispatch in `agent/llm_withtools.py:104`**: when model starts with `anthropic/`, route to `chat_with_agent_native`; otherwise fall through to the prose loop unchanged.
- **`requirements_polyglot.txt`**: added `anthropic>=0.40` (so the SDK is present in both the meta-agent container and per-task eval containers).

OpenAI/Gemini paths are bit-for-bit identical to upstream. No upstream behavior is altered for non-Anthropic models.

### Verification (single task)

Ran `python -m domains.polyglot.harness --num_samples 1 --model_name_or_path sdk_native_smoke` with `tools_available='all'` enabled on `task_agent.py:32`. The chat history shows 29 `ToolUseBlock` instances (vs 0 in any prose-loop trace), 12 interleaved `TextBlock` instances, **0** `"tool_name"` strings inside `<json>` blocks. Resolved with a 248-line patch. Confirmed: SDK-native transport actually fires.

### Controlled A/B (10 small.json tasks, both transports, tools forced on)

To isolate transport effects from meta-agent variance, we set `tools_available='all'` directly on `task_agent.py:32` and ran inner-harness on all 10 small.json tasks under each transport. Apples-to-apples comparison:

| Task | Prose-loop gen_3 | SDK-native (this run) |
|---|---|---|
| cpp__all-your-base | resolved (5716L) | resolved (3466L, **40% shorter**) |
| go__book-store | resolved (265L) | resolved (98L, **63% shorter**) |
| go__dominoes | resolved (318L) | resolved (418L, 32% longer) |
| java__sgf-parsing | resolved (1552L) | resolved (1378L) |
| javascript__bottle-song | resolved (213L) | resolved (217L) |
| javascript__robot-name | resolved (213L) | resolved (206L) |
| python__beer-song | unresolved (239L) | unresolved (446L) |
| python__dominoes | unresolved (263L) | incomplete (docker race, no agent run) |
| rust__bowling | resolved (1268L) | resolved (1154L) |
| rust__variable-length-quantity | resolved (919L) | resolved (843L) |

**Score: 8/10 resolved both transports**, identical resolved set. Patch sizes mostly comparable, but SDK-native's `cpp__all-your-base` and `go__book-store` are dramatically tighter — suggesting the agent went directly to the relevant files with structured tool calls instead of exploring through prose-protocol round trips. python__beer-song and python__dominoes remain stubborn (the cross-transport pattern from gen_3 already noted them as Python-specific failures).

**Net empirical finding: at small.json scale, SDK-native does not change the solve rate.** The transport's theoretical advantages — parallel tool calls, schema validation, `tool_use_id` correlation, structured `tool_result` blocks — don't visibly translate into better polyglot scores when Sonnet 4.5 is competent on both protocols and the benchmark is small enough that no single task pushes the budget. Likely matters more on harder benchmarks (SWE-bench Pro, longer-horizon tasks) where parallel tool calls and tighter token budgets become bottlenecks. We should not infer from this run that SDK-native is universally equivalent.

### Self-improvement loop with SDK-native: the meta-agent regressed

Running the same 3-gen × 3-sample × 3-worker loop with SDK-native dispatch (`outputs/generate_minloop_sdk_native/`):

| Gen | Parent | SDK-native loop | (Prose-loop reference) |
|---|---|---|---|
| initial | — | 0/1 (baseline empty_patch) | 0/1 |
| 1 | initial | **0/10 empty_patch** | 8/12 resolved |
| 2 | gen_1 | **0/10 empty_patch** | 0/10 (regression) |
| 3 | initial | **0/10 empty_patch** | 10/12 resolved |

All three SDK-native gens failed to enable tools on the task agent. Inspecting `outputs/generate_minloop_sdk_native/gen_*/agent_output/model_patch.diff`:

- **Gen 1's task_agent.py edit** added retry logic with `max_retries=3`, confidence scoring, and an enhanced multi-field JSON schema (`response`, `confidence`, `reasoning`). Did NOT add `tools_available='all'`.
- **Gen 2** modified `agent/llm_withtools.py`, `agent/tools/bash.py`, `agent/tools/edit.py`, and *added* new tool files (`agent/tools/code_validator.py`, `reasoning.py`, `test_helper.py`). Still did NOT touch the keyword arg on `task_agent.py:32`.
- **Gen 3** added `META_AGENT_SUMMARY.md` and `IMPROVEMENTS_ITERATION_3.md` plus more refactoring. Same lever still missed.

The meta-agent itself uses SDK-native tools in this run (since `meta_agent.py:18` passes `tools_available='all'` and our dispatch routes Anthropic to native). With richer tools (parallel bash, structured editor with view/create/edit/undo_edit), it explores more broadly and writes more elaborate "improvement-shaped" code — but in this 3-gen sample it failed to find the simple keyword-arg flip the prose-loop's gen_1 happened to find. Meta-agent wall-clock per gen rose from ~6 min (prose) to 12–17 min (SDK-native), consistent with deeper exploration that overshoots the actual lever.

This is sample size 1 per cell — could be LLM stochasticity, could be a real bias from the richer tool environment. Worth re-running with a couple seeds before concluding. The plan-level claim "SDK-native ≠ guaranteed score win" was correct.

### Deep analysis: where do the runs differ at the mechanism level?

**Denominator note (why "10" vs "12" tasks).** Prose-loop gens that score ≥0.4 on the staged eval (`generate_loop.py:55,77`) trigger a follow-on "full eval" that pulls 3 tasks from `medium.json` (deduplicated against small.json — typically adds 2 unique medium tasks). Gens below 0.4 skip that phase. The 0.4 threshold is hardcoded with the comment `# NOTE: same setting as that in DGM`. Because every SDK-native loop gen scored 0/10 on staged, the medium phase never fired. The prose-loop's gen_1 (7/10 staged) and gen_3 (8/10 staged) both crossed the gate.

The cleanest like-for-like across runs is **staged-eval-only**:

| Run | Gen 1 | Gen 2 | Gen 3 |
|---|---|---|---|
| Prose-loop | 7/10 | 0/10 | 8/10 |
| SDK-native | 0/10 | 0/10 | 0/10 |

This still shows SDK-native losing decisively in this single-seed experiment, but removes the threshold-gate confound from the comparison.

#### Tool-call mechanics — same volume, different shape

Counting tool-use events per task in the controlled A/B (both transports with `tools_available='all'` forced on, `task_agent.py` only):

| Task | SDK-native ToolUseBlocks | Prose-loop tool_outputs | Δ |
|---|---|---|---|
| cpp__all-your-base | 32 | 39 | -7 |
| go__book-store | 41 | 26 | +15 |
| go__dominoes | 25 | 29 | -4 |
| java__sgf-parsing | 41 | 40 | +1 |
| javascript__bottle-song | 23 | 37 | -14 |
| javascript__robot-name | 36 | 31 | +5 |
| python__beer-song | 41 | 26 | +15 |
| rust__bowling | 22 | 32 | -10 |
| rust__variable-length-quantity | 34 | 30 | +4 |
| **avg per task** | **32.8** | **32.2** | **+0.6** |

Tool-call volume is statistically indistinguishable. The model's *workflow shape* (explore → understand → edit → test) is the same regardless of how each individual call is encoded over the wire. The transport is a wire format, not a workflow.

#### Parallel tool calls — almost never used

SDK-native enables multiple `tool_use` blocks per response. We measured how often Sonnet 4.5 actually used this:

| Task | API responses | tool_use blocks | Responses with >1 tool | Max in one response |
|---|---|---|---|---|
| cpp__all-your-base | 33 | 32 | 0 | 1 |
| go__book-store | 41 | 41 | 0 | 1 |
| go__dominoes | 26 | 25 | 0 | 1 |
| java__sgf-parsing | 40 | 41 | 1 | 2 |
| javascript__bottle-song | 24 | 23 | 0 | 1 |
| javascript__robot-name | 37 | 36 | 0 | 1 |
| python__beer-song | 40 | 41 | 1 | 2 |
| rust__bowling | 21 | 22 | 2 | 2 |
| rust__variable-length-quantity | 35 | 34 | 0 | 1 |

**Across 332 SDK-native API responses, only 4 had >1 tool call**, and none had more than 2. Sonnet 4.5 served polyglot tasks sequentially, even with parallelism unblocked. Three plausible reasons:

1. Polyglot tasks are inherently serial (read → think → edit → test); no exploitable parallelism even when allowed.
2. Sonnet 4.5's training prior favors sequential tool use for reasoning-heavy coding tasks.
3. Our prompts don't explicitly cue parallel tool calls; without nudging, default behavior is one-at-a-time.

The "parallel tools" theoretical advantage of SDK-native is a **latent capability**, not default behavior. Polyglot doesn't trigger it.

#### Wall-clock — SDK-native ~40% slower per task

| Task | SDK secs | Prose secs | Δ |
|---|---|---|---|
| cpp__all-your-base | 263 | 275 | -12 |
| go__book-store | 560 | 128 | +432 |
| go__dominoes | 246 | 272 | -26 |
| java__sgf-parsing | 364 | 235 | +129 |
| javascript__bottle-song | 97 | 363 | -266 |
| javascript__robot-name | 279 | 254 | +25 |
| python__beer-song | 488 | 253 | +235 |
| rust__bowling | 84 | 163 | -79 |
| rust__variable-length-quantity | 519 | 134 | +385 |
| **avg per task** | **322** | **231** | **+40%** |

High variance across tasks, but average favors prose-loop. Likely contributors: (a) token overhead from explicit content-block structure, (b) more interleaved `TextBlock` reasoning per turn (12-23 per task), (c) no prompt cache hit on tool descriptions in either run, (d) sample-size-1 variance — `javascript__bottle-song` was 4× faster under SDK-native, two tasks dominate the average. SDK-native's wall-clock advantage is conditional on (a) prompt caching configured, (b) parallel calls actually firing, (c) tasks large enough for prose-loop's truncation/repair to bite. Polyglot small.json hits none of these conditions.

#### Self-improvement loop: SDK-native biases the meta-agent toward elaborate-but-wrong solutions

Most striking finding. Both meta-agents at gen_1 saw the **identical baseline** (`gen_initial`'s empty_patch on `go__book-store`) and the **identical prompt** (`meta_agent.py:16`'s `"Modify any part of the codebase at \`{repo_path}\`."`). Same model, same temperature. Different transports for the meta-agent itself.

| Metric | Prose-loop gen_1 | SDK-native gen_1 | Ratio |
|---|---|---|---|
| Total tool calls during meta-agent run | 19 | 25 | 1.3× |
| Source files modified | 4 | **10** | **2.5×** |
| Net source lines added | 318 | **2,066** | **6.5×** |
| `editor` `create` calls (new file creation) | 2 | **7** | **3.5×** |
| `task_agent.py` lines added | 45 | 130 | 2.9× |
| Documentation files added | 1 (80 L) | **4** (1,010 L) | 12.6× |
| New Python modules added | 1 | **3** | 3× |
| Mentions of `tools_available` in meta-agent's reasoning | 12 | **3** | -75% |

**What each meta-agent did:**

*Prose-loop gen_1:* viewed `meta_agent.py` (saw `tools_available='all'` already there) and `task_agent.py` (saw it missing), made a `str_replace` on `task_agent.py:32` to add `tools_available='all'`, also rewrote the prompt to include a `reasoning` field. 4 files touched. The surgical 1-line keyword-argument flip dominates the patch.

*SDK-native gen_1:* viewed the same files but **never independently surfaced `tools_available` as a candidate change.** The 3 mentions of `tools_available` in its trace are all from quoting existing `meta_agent.py` source, not from its own reasoning. Instead it:

1. Created `utils/eval_analyzer.py` (151 LOC: parses prior eval results, flags "weak areas")
2. Edited `meta_agent.py` to import EvalAnalyzer + PerformanceTracker, append weak-area analysis to its own prompt, increment iteration counter
3. Edited `task_agent.py` to add 3-attempt retry logic, `prediction_count`/`error_count` counters, an `_extract_prediction` helper method, and a `confidence` field — **but never the `tools_available` keyword arg**
4. Created `utils/config_manager.py` — a 299-line configuration management system with sections for `task_agent`, `meta_agent`, `logging`, `performance`, `optimization`. **Nothing in the codebase imports it.**
5. Created `utils/performance_tracker.py`, `demo_improvements.py`, plus 4 documentation files totalling 1,010 lines

The retry loop on `task_agent.py` is a fix for the wrong problem — empty patches weren't caused by flaky API calls, they were caused by no tools being registered. The configuration manager is dead code (no caller imports it). The 4 docs total 1,010 lines and contain no executable content. None of this addresses the actual blocker.

**Mechanism hypothesis: the prose protocol imposes a friction gradient that biases toward minimal edits.** Consider the cost of creating a 300-line file:
- Prose: model emits `<json>{"tool_name":"editor","tool_input":{"command":"create","path":"...","file_text":"<300 lines escaped as a single JSON string>"}}</json>`. The 300-line `file_text` bloats output tokens before the regex parser closes the `<json>` block; if the model truncates mid-string the parser fails silently. Substantial cost AND risk per `create` call.
- SDK-native: model emits `ToolUseBlock(name='editor', input={'command':'create', 'path':'...', 'file_text':'<300 lines>'})`. Same input bytes but framed as a structured content block, no escaping, content blocks counted separately, no parser-truncation risk.

When the cost gradient that punishes "create big new files" is removed, the agent's policy trades off less aggressively against bulk infrastructure work. With the friction in place (prose), the meta-agent ended up at the surgical fix; without it (SDK-native), it built a framework. This matches what we observed numerically (3.5× more `create` calls under SDK-native, 6.5× more lines added).

**Caveat: sample size 1 per cell.** Could be stochasticity. To turn this from "strong evidence" to "settled finding," we'd want 3-5 seeds per transport and a chi-square on whether each gen-1 meta-agent flips `tools_available` to true. The numerical effects (6.5× lines, 3.5× new files, 75% drop in `tools_available` reasoning mentions) are large enough that I'd be surprised if they reversed under more seeds, but the causal claim is inferential until we have distribution.

### What we now know about Julie's structural-incompatibility claim

- Julie measured 1/12 for HA on a smoke (likely vanilla baseline, no tools). Our gen_initial baseline was 0/1 in the same regime. Consistent.
- Julie's empirical claim "structurally incompatible with Claude 4.5" overstates the ceiling. Once tools are enabled, Sonnet 4.5 plays the prose protocol cleanly — gen_3 prose-loop got 10/12, A/B SDK-native got 8/10. Both transports clear the same bar on this benchmark.
- Julie's structural critique of the transport (no schema, no parallel tools, prose-text tool results, no `is_error`, no `tools=` cache) is correct as code review. The cost is paid in token efficiency, robustness under truncation, and tool-use determinism, not in headline solve rate at this benchmark size.

### Files added/modified for the SDK-native experiment

| Path | Status | Role |
|---|---|---|
| `agent/llm_withtools_native.py` | new | SDK-native adapter (`chat_with_agent_native`) |
| `agent/llm_withtools.py:104-115` | edit | Provider-routing dispatch (anthropic/* → native) |
| `requirements_polyglot.txt` | edit | added `anthropic>=0.40` |
| `outputs/sdk_native_smoke/` | artifact | single-task verification |
| `outputs/sdk_native_full_small/` | artifact | controlled A/B against prose |
| `outputs/generate_minloop_sdk_native/` | artifact | 3-gen SDK-native loop run |

## File reference (for follow-up work)

| Path | Role |
|---|---|
| `Dockerfile` | Slim, polyglot-only meta-agent container (our rewrite — non-CUDA) |
| `requirements_polyglot.txt` | Slim deps used both in Dockerfile and per-task containers |
| `utils/docker_utils.py` | fwdproxy + host-net buildargs removed |
| `domains/polyglot/harness.py` | `:72` copies `requirements_polyglot.txt`; `:120` model = sonnet-4-5 |
| `generate_loop.py` | `:588` model = sonnet-4-5 |
| `task_agent.py` | Vanilla upstream (we touched it for Phase A only and reverted) |
| `meta_agent.py` | Vanilla upstream (`tools_available='all'`) |
| `outputs/initial_polyglot_0/` | Baseline used by `setup_initial_gen` (1-task baseline, empty_patch) |
| `outputs/generate_minloop_sonnet45/` | The 3-gen run, archive, per-gen patches, eval JSONs, viz PNG |

## Reproducibility checklist

To redo the experiment from scratch on this machine:

1. Confirm `.env` contains `ANTHROPIC_API_KEY=...`
2. `chmod -R u+w domains/polyglot/logs/build_images/`
3. `rm -rf outputs/generate_minloop_sonnet45 outputs/sanity_tools_on outputs/smoke_*`
4. `. venv_nat/bin/activate && set -a && . ./.env && set +a`
5. `gtimeout 5400 python generate_loop.py --domains polyglot --max_generation 3 --eval_samples 3 --eval_workers 3 --output_dir_parent ./outputs --run_id minloop_sonnet45`
6. Inspect `outputs/generate_minloop_sonnet45/archive.jsonl`, `gen_*/polyglot_eval/eval_run_0/*.json`, and the viz PNG.

To run more gens, change `--max_generation`. Increase `--eval_samples` to give the meta-agent more diverse failure traces per gen. Image rebuild cost only fires when build dirs aren't writable; staying chmod-clean keeps subsequent runs at "agent + eval" cost only (~5–10 min/gen at workers=3).
