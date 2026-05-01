# Summary: SDK-native vs LiteLLM regex-prose transport in HyperAgents

## What upstream actually ships

Upstream `facebookresearch/HyperAgents` (`59a68f6`) routes all LLM calls through **LiteLLM with no `tools=` parameter** and reconstructs tool use by **regex-parsing model prose**.

| Component | Upstream code | What it does |
|---|---|---|
| LLM call site | `agent/llm.py:77` — `response = litellm.completion(**completion_kwargs)` where `completion_kwargs` only contains `model`, `messages`, `temperature`, `max_tokens` | Plain text completion. No `tools=` kwarg. |
| Param dropper | `agent/llm.py:28` — `litellm.drop_params=True` | Silently drops unsupported provider params |
| Tool protocol | `agent/llm_withtools.py:17-32` — system prompt instructs model to emit `<json>{"tool_name": ..., "tool_input": ...}</json>` blocks | Prose protocol, regex-extracted |
| Tool call extraction | `agent/llm_withtools.py:62-80` — `re.findall(r'<json>\s*(\{.*?\})\s*</json>', response, re.DOTALL)` | Regex over model output |
| Tool result feedback | `agent/llm_withtools.py:142-148` — splices result back as text wrapped in `<json>{...,"tool_output":"..."}</json>` | String-in-string, not structured `tool_result` content |
| Hard-coded constraint | `agent/llm_withtools.py:30` — `"ONLY USE ONE TOOL PER RESPONSE"` | Parser-side limit; not a model limit |

Empirically confirmed by our gen_3 chat trace at `outputs/generate_minloop_sonnet45/gen_3/polyglot_eval/eval_run_0/go__book-store.md`:
- 52 `<json>` blocks, 26 `"tool_output"` strings, **0** SDK `tool_use` content blocks.
- Same task under our SDK-native adapter at `outputs/sdk_native_smoke/sdk_native_smoke_0/go__book-store.md`: **29 `ToolUseBlock` instances, 0 `<json>{"tool_name":...}</json>`** — confirming we genuinely bypassed the prose protocol.

This matches the structural critique in `Julie_report.md` (2026-04-24): "the released tool-loop is structurally incompatible with every Claude 4.5-family model" — which we read as a code-review claim about the wire format. The reasons (no JSON-Schema validation, no `tool_use_id` correlation, prose-string tool results, no `is_error` semantics, no `tools=` cache, parser truncation under `max_tokens`) are all real and visible in the upstream source.

## The drop-in we shipped

We added an SDK-native adapter that mirrors `chat_with_agent`'s contract, routes Anthropic models to `anthropic.Anthropic().messages.create(tools=[...])`, and falls through to the prose loop for OpenAI/Gemini.

| File | Change |
|---|---|
| `agent/llm_withtools_native.py` | New, ~140 LOC. SDK-native loop: load HA's tools via `agent.tools.load_tools` (same path as prose loop), translate to Anthropic `tools=[{name, description, input_schema}]` (HA's tool schemas already JSON Schema — direct map), iterate `messages.create` while `stop_reason == "tool_use"`, dispatch each `ToolUseBlock` via `tools_dict[name]['function'](**tool_input)`, append `tool_result` content blocks. Wraps final assistant text as `<json>{"response": "<text>"}</json>` so `extract_jsons` (`utils/common.py:11-30`) finds the same shape it expects. |
| `agent/llm_withtools.py:104-115` | 5-line dispatch: `if model.startswith("anthropic/"): from agent.llm_withtools_native import chat_with_agent_native; return chat_with_agent_native(...)`. Non-Anthropic models bit-for-bit unchanged. |
| `requirements_polyglot.txt` | `+anthropic>=0.40` |

Verified at `outputs/sdk_native_smoke/`: single-task eval on `go__book-store` resolved with 248-line patch, chat trace shows 29 native `ToolUseBlock` invocations.

## Empirical comparison (controlled A/B, both transports with `tools_available='all'` forced on)

Run dirs:
- Prose: `outputs/generate_minloop_sonnet45/gen_3/polyglot_eval/eval_run_0/`
- SDK-native: `outputs/sdk_native_full_small/sdk_native_full_small_0/`

| Metric | Prose-loop | SDK-native | Δ |
|---|---|---|---|
| Resolved (small.json, 10 tasks) | **8/10** | **8/10** | 0 |
| Identical resolved set? | yes (same 8 tasks) | yes | — |
| Avg tool calls per task | 32.2 | 32.8 | +0.6 |
| Responses with >1 tool_use (parallel) | N/A (forbidden by prompt) | **4 / 332** | nearly zero |
| Avg wall-clock per task | 231 s | **322 s (+40%)** | SDK slower |
| Avg patch lines (resolved) | 992 L | 1,005 L | similar |

**Solve rate is identical.** The transport's theoretical advantages (parallelism, schema validation, structured `tool_result`, `is_error` flag, `tools=` cache) don't manifest as score gains on small.json because:

1. **Polyglot tasks are inherently sequential** (read → think → edit → test). Sonnet 4.5 emitted 1 tool per response 99% of the time even when SDK-native unblocked parallelism. Ref: `outputs/sdk_native_full_small/sdk_native_full_small_0/*.md`, counted via `Output: \[.*ToolUseBlock` regex.
2. **Sonnet 4.5 is competent on both protocols** when the prompt is clear. Julie's "1/12" measurement appears to have been the unmodified upstream baseline (no `tools_available='all'`), where the issue is "no tools registered" rather than "transport unusable."
3. **Wall-clock loss to SDK-native** comes from token overhead in structured `[TextBlock, ToolUseBlock]` content blocks vs prose-loop's single text blob, and from neither run enabling Anthropic prompt caching for the `tools=` array.

## The unexpected finding: 3-gen self-improvement loop regressed under SDK-native

| Gen | Parent | Prose-loop staged | SDK-native staged |
|---|---|---|---|
| initial | — | 0/1 (baseline empty_patch) | 0/1 |
| 1 | initial | **7/10 resolved** | **0/10 empty_patch** |
| 2 | varies | 0/10 (regression) | 0/10 |
| 3 | gen 1 / initial | **8/10 resolved** | **0/10** |

Same model, same prompt (`meta_agent.py:16` — `"Modify any part of the codebase at \`{repo_path}\`"`), same baseline `gen_initial` data, different transport for the meta-agent. Run dirs: `outputs/generate_minloop_sonnet45/` (prose) and `outputs/generate_minloop_sdk_native/` (SDK-native).

The meta-agent's job in gen_1 is to discover that `task_agent.py:32` calls `chat_with_agent(..., logging=self.log)` without `tools_available='all'`, while `meta_agent.py:18` calls it with that flag — so the task agent never has tools, hence empty patches. The lever is one keyword argument.

**Quantified divergence at gen_1** (raw data: `outputs/generate_minloop_sdk_native/gen_1/agent_output/model_patch.diff` and same path under prose-loop):

| Metric | Prose gen_1 | SDK gen_1 | Ratio |
|---|---|---|---|
| Total tool calls (meta-agent run) | 19 | 25 | 1.3× |
| Source files modified | 4 | **10** | 2.5× |
| Net source lines added | 318 | **2,066** | **6.5×** |
| `editor` `create` calls | 2 | **7** | 3.5× |
| `task_agent.py` lines added | 45 | 130 | 2.9× |
| Documentation files added (LOC) | 1 (80 L) | **4 (1,010 L)** | 12.6× |
| New Python modules | 1 | 3 | 3× |
| Mentions of `tools_available` in meta-agent's reasoning | 12 | **3** | 0.25× |

**Direct quotes** (file: `outputs/generate_minloop_sonnet45/gen_1/agent_output/meta_agent_chat_history.md`):

> Output: 'Great! Now let me enhance the TaskAgent to improve its reasoning and error handling capabilities: ... `"new_msg_history = chat_with_agent(instruction, model=self.model, msg_history=[], logging=self.log, tools_available='all')"`'

That's the prose-loop meta-agent flipping the lever. It also said in its summary:

> "Enabled tool usage (`tools_available='all'`) for solving complex tasks"

By contrast (file: `outputs/generate_minloop_sdk_native/gen_1/agent_output/meta_agent_chat_history.md`):

> Output: [TextBlock(text="Excellent! Now let's add one more enhancement - a configuration management system:"), ToolUseBlock(name='editor', input={'command': 'create', 'path': '/hyperagents/utils/config_manager.py', 'file_text': '...299 lines of config management code...'})]

The SDK-native meta-agent built `utils/config_manager.py` (299 LOC), `utils/performance_tracker.py`, `demo_improvements.py`, and 4 markdown docs (1,010 LOC). Nothing in the codebase imports `config_manager.py` — it's dead code. The `task_agent.py` edit added retry logic and a confidence-score field, but **never the `tools_available='all'` flip**. All 3 of its 3 mentions of `tools_available` in its trace are quotes of existing `meta_agent.py` source — never its own reasoning.

## Most likely mechanism (hypothesis)

**Friction gradient.** Cost of creating a 300-line file under each protocol:

- *Prose:* model must emit `<json>{"tool_name":"editor","tool_input":{"command":"create","path":"...","file_text":"<300 lines escaped as a single JSON string>"}}</json>`. The 300-line `file_text` bloats output tokens before the regex parser closes the `<json>` block. If the model truncates mid-string, `re.findall(r'<json>\s*(\{.*?\})\s*</json>')` fails silently. Substantial cost AND risk per `create` call.
- *SDK-native:* `ToolUseBlock(name='editor', input={'command':'create', 'path':'...', 'file_text':'<300 lines>'})`. Same input bytes but framed as a structured content block, no escaping, no parser-truncation risk.

Under prose, the policy gradient punishes "create big new files" and rewards "make the smallest edit that changes behavior." Under SDK-native, that gradient is largely absent — the marginal cost of `create` ≈ marginal cost of `view`. Without the friction nudging toward minimal edits, the meta-agent reaches for elaborate-but-irrelevant infrastructure work.

This is the most direct empirical consequence of the transport difference we found: **same solve rate at the inner-harness level, but a behavioral shift in the meta-agent that hurts the self-improvement loop when richer tools remove the natural minimality bias.**

## Caveats

- **Sample size 1 per cell.** Both 3-gen loops are single seeds. The numerical effects are large (6.5× lines, 3.5× new files, 75% drop in `tools_available` reasoning mentions) so I'd be surprised if they reversed under more seeds, but the causal claim "SDK-native makes the meta-agent over-engineer" is inferential until we run 3-5 seeds.
- **Polyglot small.json may be too small** to surface SDK-native's intended advantages. On longer-horizon benchmarks (SWE-bench Pro), where parallelism, prompt caching, and structured error semantics actually bite, SDK-native may pull ahead. We did not test that here.
- **`tools_available='all'` asymmetry is upstream-default**, verified at `meta_agent.py:18` and `task_agent.py:32` of `facebookresearch/HyperAgents@59a68f6`. Not introduced by us. The asymmetry is the *intended substrate* the meta-agent is supposed to overcome — empty patches at `gen_initial` are the experimental starting state, not a bug.

## Files / artifacts referenced

| Path | What |
|---|---|
| `agent/llm.py:77`, `agent/llm_withtools.py:62-80,142-148` | Upstream prose-protocol code |
| `agent/llm_withtools_native.py` | Our SDK-native adapter |
| `agent/llm_withtools.py:104-115` | Provider-routing dispatch |
| `requirements_polyglot.txt` | `anthropic>=0.40` added |
| `outputs/sdk_native_smoke/` | Single-task verification |
| `outputs/sdk_native_full_small/` | Controlled A/B (10 tasks, tools forced on) |
| `outputs/generate_minloop_sonnet45/` | 3-gen prose-loop run |
| `outputs/generate_minloop_sdk_native/` | 3-gen SDK-native run |
| `outputs/generate_minloop_*/gen_1/agent_output/meta_agent_chat_history.md` | Both meta-agents' verbatim chat traces |
| `outputs/generate_minloop_*/gen_*/agent_output/model_patch.diff` | Both meta-agents' diffs |
| `Julie_report.md` (2026-04-24) | Original transport-level critique |
