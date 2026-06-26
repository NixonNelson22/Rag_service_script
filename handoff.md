# Handoff: nvim minuet + RAG completions

## Goal
Wire minuet-ai.nvim → local Ollama model with RAG context from the project FAISS daemon, producing crisp inline code completions.

## Current state: BLOCKED

Model invocation reaches Ollama with the correct FIM-token-wrapped prompt, but every completion (regardless of input) returns generic English prose, typically starting with `" out of the box. The only thing that is..."`. Even with `temperature=0` and very different prompts, the output is essentially identical — the model is ignoring the surrounding code context.

## Files changed

### `~/.config/nvim/lua/plugins/AI.lua` — rewritten
- Old config used `provider = "openai_compatible"` against `/v1/chat/completions` with `gemma:2b` and a fake `prompt_engineering` hook that minuet silently ignored. No completions worked.
- Now uses `provider = "openai_fim_compatible"`, model `qwen2.5-coder:3b-base`, with a `transform` hook rewriting requests to Ollama's `/api/generate` endpoint (because `/v1/completions` does NOT honor the `suffix` field even on Ollama 0.23.4 — verified by direct curl).
- Custom `get_text_fn` reads `json.response` (Ollama native shape).
- Sync RAG context fetch via `vim.system({"nc", "-U", "-N", "-q", "1", socket})` against `~/.rag_faiss/query.sock`, injected as commented project context in `template.prompt`.
- Socket path bug: original config hardcoded `/tmp/rag_service.sock` (doesn't exist). Real socket lives at `~/.rag_faiss/query.sock`.

### `~/.config/nvim/lua/plugins/lualine.lua` — fixed empty component
- `lualine_x[1]` was a bare `{}` (commented-out `require 'minuet.lualine'`). Replaced with active `require('minuet.lualine')` call.

## Verified working
- RAG daemon up: `systemctl --user status rag-indexer.service` → running 8h+. Socket at `~/.rag_faiss/query.sock` accepts legacy nvim protocol (`{"query","cwd","k"}` → formatted text).
- Ollama 0.23.4 server running (binary at `/usr/local/bin/ollama`, started fresh after reinstall).
- FIM template applied correctly server-side: response `context` array shows token IDs 151659 (`<|fim_prefix|>`), 151661 (`<|fim_suffix|>`), 151660 (`<|fim_middle|>`) wrapping the user's prefix/suffix as expected.

## What was tried and failed

| Model | Endpoint | Outcome |
|---|---|---|
| `gemma:2b` | `/v1/chat/completions` (chat) | Rambling prose, ignores completion contract |
| `qwen2.5-coder:3b` (instruct) | `/v1/completions` | `suffix` field ignored; returned prose continuation |
| `qwen2.5-coder:3b` (instruct) | `/api/generate` with `prompt`+`suffix` | FIM tokens applied per response context, but model still emits prose |
| `qwen2.5-coder:3b-base` | `/api/generate` with `prompt`+`suffix` | Same pathology — `" out of the box. The only thing..."` for every input |

Manually embedded FIM tokens in the prompt (`<|fim_prefix|>...<|fim_suffix|>...<|fim_middle|>`) with `raw:true` were also attempted; produced the same prose. So neither template-driven nor manual FIM is yielding code completions from these two qwen2.5-coder variants.

## Hypotheses to investigate next

1. **Ollama 0.23.4 regression on FIM token handling.** The token IDs appear in the context array, but the model may not be treating them as the trained special tokens during generation. Worth comparing against an older Ollama (0.20.x) or testing the same model directly via `llama.cpp` to isolate Ollama as the suspect.
2. **Quantization (Q4_K_M default) damaging FIM behavior on small qwen2.5-coder.** Try `qwen2.5-coder:3b-base-q8_0` or `fp16`.
3. **Try a different FIM-trained model** — `deepseek-coder:1.3b-base`, `starcoder2:3b`, or `codestral` — to confirm the integration shape is sound and the issue is model-specific.
4. **Bypass Ollama entirely** — run `llama-server` from llama.cpp with the qwen2.5-coder GGUF and hit its `/v1/completions` (which does honor `suffix`).

## How to resume

1. Pick a hypothesis above and try one model swap at a time.
2. End-to-end smoke test (no nvim involved):
   ```bash
   curl -s http://localhost:11434/api/generate -d '{
     "model":"<model>",
     "prompt":"def add(a, b):\n    return ",
     "suffix":"\n\nprint(add(2, 3))",
     "stream":false,
     "options":{"num_predict":10,"temperature":0.0}
   }' | jq .response
   ```
   Expected: `"a + b"` or similar. If still prose, the integration is fine and the model is the problem.
3. Once a working `(model, endpoint)` pair is identified, only the `model` field in `~/.config/nvim/lua/plugins/AI.lua` should need updating — the `transform` and `get_text_fn` shape is generic Ollama-native and won't need to change.

## Notes
- minuet's `transform = { fn }` receives `(end_point, headers, body)` and must return the same triple. See `~/.local/share/nvim/lazy/minuet-ai.nvim/lua/minuet/backends/openai_base.lua:152`.
- `n_completions = 1` is set; raising it multiplies request load.
- `vim.system({...}):wait()` blocks the editor's main loop — 1.5s timeout caps the freeze if the RAG daemon is slow. If this becomes annoying, move RAG context fetch off the hot path (cache by buffer/cursor proximity, or skip on autotrigger).
