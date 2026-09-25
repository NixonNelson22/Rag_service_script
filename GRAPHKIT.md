# graphkit

Canned [graphify](https://github.com/safishamsi/graphify) pipeline. Replaces the long inline `python -c "..."` blocks the graphify skill emits on every run — a skill calls `graphkit.py` by path instead, so the orchestration code is written once here, not re-emitted (and re-tokenized) per run.

## Run model

graphkit imports `graphify`, so it **must** run under the interpreter that has graphify installed — the pipx/uv venv (py3.12), **not** rag-service's venv (py3.14). The graphify skill caches that interpreter at `<repo>/graphify-out/.graphify_python`:

```bash
GP=$(cat graphify-out/.graphify_python)
$GP ~/RAG_SERVICE/graphkit.py <subcommand> .
```

No install, and no *import* coupling to rag-service — it's a standalone single file run by the graphify interpreter. State lives under `<repo>/graphify-out/` (override with `--out`), identical to graphify's own temp layout, so the two are interchangeable mid-pipeline.

`detect` does shell out to `rag_service.py --claims` (via `../.venv/bin/python`) to learn which subtrees another rag project already owns. That is a subprocess, not an import — rag-service's deps (faiss, ollama, pathspec) are not importable under the graphify interpreter. It fails soft: a missing venv, registry or daemon just means no exclusions.

## Subcommands

| cmd | does |
|---|---|
| `detect PATH [--no-rag-excludes]` | scan corpus → `.graphify_detect.json` (+ prints counts). Skips subtrees a `# rag:project` directive or a nested rag project claims, so a submodule is not graphed here *and* indexed there; `--no-rag-excludes` graphs them anyway |
| `ast PATH` | AST-extract code → `.graphify_ast.json` |
| `semcache PATH` | check semantic cache → `.graphify_cached.json` / `.graphify_uncached.txt` |
| `semgemini PATH` | semantic-extract uncached docs via Gemini (needs `openai` + `GEMINI_API_KEY`) |
| `semnone PATH` | write empty semantic (code-only corpus) |
| `semmerge PATH` | merge `.graphify_chunk_*.json` + cache → `.graphify_semantic.json` |
| `extract PATH` | merge AST + semantic → `.graphify_extract.json` |
| `build PATH [--directed]` | build/cluster/analyze → `graph.json`, `GRAPH_REPORT.md`, `.graphify_analysis.json` |
| `health PATH [--directed]` | read-only integrity diagnostic (dangling/missing/collapsed edges) |
| `relabel PATH --labels-file F [--directed]` | regen report with community labels `{"0":"Name",...}` |
| `finish PATH` | save manifest, update `cost.json`, delete temps |
| `autobuild PATH [--directed] [--backend none\|gemini] [--no-rag-excludes]` | detect→ast→semantic→extract→build→health (stops before `relabel`/`finish`) |

## Semantic extraction: who does the LLM work

- **code-only** → `autobuild` (no LLM).
- **docs + Gemini key** → `autobuild --backend gemini` (`$GP -m pip install openai` first — Gemini backend rides the openai client).
- **docs, no key** → host (Claude) subagents do it: `ast` + `semcache`, dispatch one `general-purpose` agent per ≤25-file chunk writing `.graphify_chunk_NN.json`, then `semmerge` → `extract` → `build` → `health`.

Used by the `graphrag` skill (`~/.claude/skills/graphrag/SKILL.md`).
