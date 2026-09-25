# Handoff — submodule dedup, per-project config, Go chunking

Working dir: `/home/nixonpaliakkara/RAG_SERVICE`
Date: 2026-09-25
Mode: coach-mode OVERRIDDEN by user this session — assistant wrote code. Global CLAUDE.md still say coach; override was verbal, die with session.

## Problem found

Three registry entries (`actis_rmm` 754, `cloud` 816, `backend` 502 chunks) all indexed `Actis_RMM/Cloud/backend/**` — same files embedded 3x — and all three pointed at `/home/nixonpaliakkara/Actis_RMM`, now gone.

`Actis-RMM-local-scenario/.ragignore` already held fix as *prose comment* ("the two submodules are ALREADY separate rag projects") plus two plain ignore lines, matching `depends_on` hand-maintained in `projects.json`. Same fact twice, synced by hand. Task = make that comment machine-readable.

## Decisions

- **Dedup granularity per-chunk, not per-repo.** First cut gated dedup on repo `head_sha` equality; user killed it — submodule pinned, working clone move every commit, so equality fire ~never and warn constantly. Proof from this repo: submodule `Actis-RMM-onprem` @ `6b83550` vs standalone clone @ `d0384a0` (now `217f9046`), same `origin_url`. Replaced with `chunk_hash()` (blake2b, 12 bytes) stored as `chash` on every chunk; `query_hits` keys dedup on it (`CHASH_KEY`), fall back to path/line for pre-hash indexes. Identical code collapse across checkouts, diverged code stay visible from both.
- **Subtree skipping need exact evidence.** Only two things claim subtree: explicit `# rag:project <dir> = <project>` directive in `.ragignore` (parsed by `CLAIM_RE`, live in comment so git/ripgrep still read file as plain gitignore), or registered `repo_path` nested under this repo. Shared `origin_url` is *reported only*, never auto-claimed — skipping mean accepting other checkout's revision, a judgement call.
- Claim naming unregistered project, or one whose `repo_path` gone, is **refused with warning and indexed here** — typo degrade to "indexed twice", never "silently missing".
- `.ragconfig.toml` at repo root: `extensions` REPLACES list, `skip_dirs` UNIONs with built-ins (cannot un-skip `.git`/`node_modules`), `max_file_bytes`. Asymmetry deliberate. Malformed TOML log and fall back to globals rather than index nothing. Root only — nested config files not read, unlike `.ragignore`.
- **`extensions` rule: dot = extension, no dot = literal filename.** `".go"` match by suffix case-insensitively; `"Dockerfile"` match that exact name. Extensionless files are ONLY reachable via the filename form and `--init-config` never proposes one — user decides. Earlier "leading dot optional" leniency dropped: it silently turned `"Dockerfile"` into `".dockerfile"`, which match nothing.
- **`--init-config` KEPT** (user confirmed 2026-09-25) after an accuracy audit found it overstated coverage: it proposed `Dockerfile` (inert) and counted a 1.45MB `.txt` that indexing skip for size. Fixed by giving `index_repo` and the generator ONE matcher, `wanted(fname, exts, names)`, and applying `MAX_FILE_BYTES` inside `scan_repo`. Re-verified: claimed counts == accepted counts, exact, on both `Actis-RMM-onprem` and `RAG_SERVICE`. Oversize and extensionless files now reported in comments instead of mis-counted.
- **`is_sensitive(name)` check name, suffix AND prefix.** Routing extensionless files to a new bucket bypassed the extension-only secret filter and `.env` appeared in generated output — `Path(".env").suffix` is `""`. The test asserting no `.env`/`.pem`/`.key`/`secret` in generated text caught it. Keep that test.
- **graphkit shells out, no import.** `graphkit.py rag_claims()` call `rag_service.py --claims <repo> --json` via `.venv/bin/python`. Verified `rag_service` NOT importable under graphify interpreter (`ModuleNotFoundError` — no faiss/ollama/pathspec there). Fail soft. Match [[feedback-reuse-cli]].

## Changes

- `rag_service.py`: `load_ignore_spec()` now return `(spec, claims)`; `load_repo_config()`, `resolve_claims()`, `git_identity()`, `submodules()`, `chunk_hash()`, `scan_repo()`, `generate_config()`. New CLI: `--claims REPO --json`, `--init-config REPO [--dry-run]`. `_update_registry` store `origin_url`/`head_sha`.
- tree-sitter Go wired: `.go` → `function_declaration`, `method_declaration`, and `type_spec` unwrapped from `type_declaration` via `WRAPPER_TYPES` (Go put name on inner spec). `uv add tree-sitter-go`. Verified on real repo: 83 `.go` files → 590 chunks, 455 funcs + 86 types + 40 methods, only 9 char-chunk fallbacks.
- `graphkit.py`: `detect` pass claimed subtrees to graphify's `extra_excludes` (gitignore syntax, anchored at scan root, applied last so it beat `.graphifyignore`/`.gitignore`); `--no-rag-excludes` overrides.
- `~/.claude/skills/graphrag/SKILL.md`: QUERY Step 1 no longer auto-build missing graph; `reindex` marked explicit-ask-only; hardcoded `cloud`/`backend` example ids removed (both deleted — stale id fail as "no results", not error); three Honesty Rules added (unindexed extension ≠ missing code; `rag_symbol` blind outside five grammars; chunk dedup mean one hit may stand for several checkouts).
- `test_ragconfig.py` — 8 asserts, no framework. Dead code removed: commented-out `run_daemon` loop, `COOLDOWN_SUCCESS_SEC`/`COOLDOWN_RETRY_SEC`/`DAEMON_POLL_SEC`, unused `wrappers` local. `ruff --select F,ARG,ERA` clean.
- Examples: `ragconfig.example.toml`, `ragignore.example`.

## Verified

End-to-end integration test (scratchpad, sandboxed `ROOT_DIR`/`REGISTRY_PATH`, never touched `~/.rag_faiss`): built real git submodule scenario with diverged revisions. Identical file → 1 hit; diverged file → 2 hits, both revisions visible. Adding directive: umbrella 3 → 1 chunks, no `vendor-dep` paths, `depends_on` auto-wired to `['dep']` without being passed in, code still answerable via dep project. `.ragconfig.toml extensions=[".go"]` → only `.go`, chunked as `function_declaration`.

## Done to live state

- Deleted `actis_rmm`, `cloud`, `backend` (dead paths). `delete_project` auto-stripped them from other projects' `depends_on`.
- `systemctl --user daemon-reload` + restart — *running* daemon had stale env missing `.go,.sh,.json`; installed unit already had them, no reload had happened.
- Reindexed `actis_rmm_onprem`: 249 → 1341 chunks (590 `.go`, 408 `.md`, 200 `.json`, 127 `.yaml`).

## Open items (priority order)

1. **`cloud` unregistered, its code in no index.** `Actis-RMM-local-scenario/.ragignore` still skip `Actis-RMM-cloud/` with plain line, graphkit now exclude it too. Either re-register at `/home/nixonpaliakkara/Actis-RMM-local-scenario/Actis-RMM-cloud`, or drop ignore line and let `local_scenario` index it inline.
2. **`local_scenario` not reindexed** — still 249 chunks from before, no `chash`, no `origin_url`/`head_sha`.
3. Convert `Actis-RMM-local-scenario/.ragignore` plain lines to `# rag:project` directives so `depends_on` stop being hand-maintained.
4. Dead-ish, not removed, need decision: with `run_daemon` gone, **nothing calls `index_repo(force=False)`**, so whole X11 idle apparatus (`_XScreenSaverInfo`, `_load_x_libs`, `_get_display`, `get_idle_ms`, `is_idle`, `RAG_IDLE_MS`, ~80 lines) unreachable, `force` param vestigial. Related real bug: `rag_service.py` CLI do `force=args.force or True` — always True, so `--force` is no-op.
5. MCP server could carry this guidance to agents: `FastMCP.__init__` accept `instructions=` (confirmed in installed SDK) and `rag_mcp_server.py:13` is bare `FastMCP("rag-service")`. Strongest channel is tool's *return value* (unavoidable) — e.g. `rag_query` on zero hits naming project's configured extensions. Answered as question; not built.

## Process notes (carry-forward)

- Handoff live at repo ROOT `handoff.md`, NOT `.claude/handoff.md`. No `.claude/` dir in this repo. Skill's canonical path not resolve here.
- Two corrections received this session, both saved: [[feedback-no-unprompted-indexing]] (never start index run on my own — burn iGPU embedding minutes and overwrite live store) and [[feedback-answer-questions-first]] ("can we X / I doubt X" is a question; answer and offer, don't build).
- Previous handoff entry (nvim minuet + RAG completions) still BLOCKED, untouched this session.
- Integration test at `<scratchpad>/test_submodule_dedup.py`, deliberately NOT in repo — need git + ollama and ~30s real embedding. Offered, not added.
---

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
