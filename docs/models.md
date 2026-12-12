# Open-weight models: what to run, and how

Nothing in this tool assumes a specific model family. It assumes an
**OpenAI-compatible `/v1/chat/completions`** endpoint and, ideally, tool calling.

## Endpoint recipes

### Ollama (easiest, local)

```bash
ollama serve
ollama pull qwen3-coder:30b
```

```toml
[provider]
base_url = "http://127.0.0.1:11434/v1"
model = "qwen3-coder:30b"
api_key_env = ""          # local endpoints accept any bearer token
tool_mode = "native"
```

Ollama's `/v1` surface supports `tools` for models trained on tool calling. Verify with
`oat doctor` — it sends one tiny request and reports whether a native tool call came back.

### Ollama cloud models (hosted weights, same daemon)

Ollama serves its larger hosted models through the same local `/v1` API, so nothing in
`oat.toml` changes — only the model name:

```toml
[provider]
base_url = "http://127.0.0.1:11434/v1"
model = "gpt-oss:120b-cloud"     # e.g. also deepseek-v4.1-flash:1017-cloud
tool_mode = "native"
```

Verified with `oat doctor`: native tool calling works for the current cloud tags. Two things to
know:

- **Prompts leave your machine.** Cloud models are hosted; the local-first privacy property only
  holds for local weights.
- **`/v1/models` does not list them.** They are resolved on demand, so `oat doctor` treats a
  `*:cloud` / `*-cloud` name as valid and probes it instead of warning.

### vLLM (throughput, serving your own quantisation)

```bash
vllm serve Qwen/Qwen3-Coder-30B-A3B-Instruct --port 8000 \
  --enable-auto-tool-choice --tool-call-parser hermes
```

```toml
[provider]
base_url = "http://127.0.0.1:8000/v1"
model = "Qwen/Qwen3-Coder-30B-A3B-Instruct"
```

The tool-call parser flag matters: without it the server returns prose instead of
`tool_calls`, and you should switch to `tool_mode = "json"`.

### llama.cpp server (single GGUF, laptop)

```bash
llama-server -m models/qwen3-coder-30b-Q4_K_M.gguf --port 8080 --jinja
```

```toml
[provider]
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3-coder-30b"
tool_mode = "auto"      # native when the chat template supports it, JSON otherwise
```

### LM Studio

Enable the local server (default port 1234) and use `http://127.0.0.1:1234/v1`.

### Hosted open weights (OpenRouter, Together, DeepInfra, Fireworks)

```toml
[provider]
base_url = "https://openrouter.ai/api/v1"
model = "qwen/qwen3-coder"
api_key_env = "OPENROUTER_API_KEY"
price_in_per_mtok = 0.20
price_out_per_mtok = 0.80
```

```bash
export OPENROUTER_API_KEY=...
oat doctor
```

Set `price_in_per_mtok` / `price_out_per_mtok` if you want `max_cost_usd` to mean anything.

## The JSON protocol (`tool_mode = "json"`)

Plenty of strong open models are not trained for native tool calls, and some servers do not
implement them. In JSON mode the harness sends no `tools` field and instead instructs the model to
answer every turn with exactly one fenced block:

```json
{"tool": "write_file", "args": {"path": "app/calc.py", "content": "..."}}
```

The parser accepts `tool` / `name` / `function.name` and `args` / `arguments` / `input`, plus a
`tool_calls` array, so models that invent their own shape still work. It reads the last valid
block in the message and ignores prose around it.

`tool_mode = "auto"` sends native tools but still parses a JSON block when no tool call comes back.
That is the safest default for a model you have not tested.

## Model choice per role

Planning is the hard part; implementation is the token-heavy part; review is the judgement part.

| Role | What it needs | Suggest |
|---|---|---|
| `architect` | instruction following, repository reading, structured output | the strongest model you can afford |
| `backend-engineer` / `frontend-engineer` | code editing, tool use, patience | a solid coding model; this is where you burn tokens |
| `test-engineer` | writing tests, running commands, reading output | same as implementers |
| `code-reviewer` | sceptical reading, no tool use needed | a strong instruct model; read-only tools keep it cheap |
| `release-engineer` | almost nothing (delivery is deterministic) | can share the smallest model |

```toml
[roles.architect]
model = "your-strongest-planner"

[roles.code-reviewer]
model = "your-strongest-instruct"
```

Any role without a `model` inherits `[provider].model`.

## Context and turns

- `max_tokens` (provider) is the reply budget per turn — 4096–8192 is plenty for edits.
- Per-role `max_turns` bounds a single assignment; `[limits].max_total_turns` bounds the run.
- The agent trims old tool output when a session grows past ~150k characters, so a 32k-context
  model degrades rather than crashes. Prefer 64k+ context for implementation roles.
- Long `read_file` results are paginated (`start_line`, `max_lines`); `grep` is usually cheaper
  than reading whole files, and the prompts say so.

## Turn economy

Chatty models spend turns reading. A local 20B model has been observed using 17 of 20 turns
exploring before its first edit; the same task with a 40-turn budget completed normally. The
defaults (50 turns for implementers, 400 for the run) are sized for that behaviour. If a role keeps
ending with `turn limit reached`, raise its `max_turns` rather than the global budget, and check the
transcript in `.agent/state/issue-N/transcripts/` to see whether it was reading or looping.

## What actually breaks with small models

| Symptom | Cause | Fix |
|---|---|---|
| Contract rejected: "no owned files" | model returns tasks without file paths | stronger architect model; the validator retries once with feedback |
| Plan uses odd field names | `owned_files`, `dependencies`, `description`, `role: developer` | normalised automatically; only missing *ownership* fails validation |
| Contract rejected: "claimed by both" | overlapping ownership | same — or write the contract yourself and approve it |
| Agent edits files it does not own | ignored the brief | ownership violations are recorded in the run notes and the PR body |
| Agent never commits | expects the harness to | the harness auto-commits leftovers, so the handoff still exists |
| Prose instead of tool calls | no native tool support | `tool_mode = "json"` |
| HTTP 500 `error parsing tool call` | the model truncated its own tool-call JSON | the harness re-asks the turn with a nudge (3 tries), then fails the role honestly |
| Checks fail with `No module named pytest` | the verifier inherits the CLI's environment | point `[project].checks` at the interpreter that owns your tooling |
| A held-out check is malformed (exit 127, `File "<string>"` syntax error) | the model wrote a multi-statement `python -c` that does not parse | the run stops and names the check; fix the contract, not the code — `oat holdouts --issue N` |
| Endless small edits | weak self-checks | lower `max_turns`; the turn limit is a feature |

The honest summary: this pipeline makes a competent open model behave like a team. It does not
turn a 4B model into one. Use `oat doctor`, run one small issue, and read the transcripts in
`.agent/state/issue-N/transcripts/` before trusting it with a big one.
