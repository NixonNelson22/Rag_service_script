# RAG_SERVICE

Local code-RAG + knowledge-graph stack for Linux:

- **`rag_service.py`** — per-project FAISS + BM25 + tree-sitter code index, run as
  a Unix-socket daemon. Hybrid retrieval (vector + keyword, RRF-fused), multi-project
  with dependency fan-out. Embeddings via Ollama (`nomic-embed-text`, Vulkan iGPU).
  Symbol chunking for Python, Go, JS/TS/TSX and HTML; other extensions fall back
  to fixed-size character windows.
- **`rag_mcp_server.py`** — MCP (stdio) bridge exposing 7 retrieval tools to Claude.
- **`graphkit.py`** — canned [graphify](https://github.com/safishamsi/graphify)
  pipeline; builds a per-repo knowledge graph. See `GRAPHKIT.md`.
- **nvim minuet** completion wiring — see `handoff.md` (currently blocked).

## Setup

Full dependency list and reproduce-from-scratch steps: **[SETUP.md](SETUP.md)**.

Quick verify of a running stack:
```bash
systemctl --user is-active rag-indexer.service && claude mcp list
```

The `ragkit` skill (`~/.claude/skills/ragkit/`) doctors and operates the running
stack; `graphify` / `graphrag` skills drive the graph side.

## Per-project configuration

Two optional files at a repo root, both read at index time. Annotated templates
live here — `ragconfig.example.toml` and `ragignore.example`:

```bash
cp ~/RAG_SERVICE/ragconfig.example.toml <repo>/.ragconfig.toml
cp ~/RAG_SERVICE/ragignore.example      <repo>/.ragignore
```

**`.ragconfig.toml`** — indexer knobs for this repo. Every key is optional and
falls back to the `RAG_*` environment defaults.

```toml
# ".go" = extension (case-insensitive); "Dockerfile" = exact filename
extensions     = [".go", ".sql", ".md", "Dockerfile"]  # replaces the global list
skip_dirs      = ["vendor", "testdata"]                # UNION with the built-ins
max_file_bytes = 400_000
```

`skip_dirs` only ever adds: a config cannot un-skip `.git`, `node_modules`,
`site-packages` and friends. A malformed file logs an error and falls back to
defaults rather than indexing nothing.

**Root only.** Only the `.ragconfig.toml` at the root of the repo being indexed
is read — nested ones are ignored, unlike `.ragignore`, which is collected at
every depth. So a submodule's own `.ragconfig.toml` does **not** apply when a
parent project walks into it: those files get the parent's extension list, and
the same bytes would chunk differently depending on which project reached them.

Claim the subtree instead of indexing it inline, and the question disappears —
the project that owns the code is the one whose config governs it:

```
# rag:project <submodule-dir> = <project>
```

**`.ragignore`** — gitignore syntax, plus one directive:

```
# rag:project Actis-RMM-onprem/ = actis_rmm_onprem
```

That claims the subtree for an already-registered project: it is skipped here
and the project is added to this one's `depends_on`, so the code is still
reachable at query time but embedded exactly once. The directive lives in a
comment so git and ripgrep still read the file as plain gitignore.

### Duplicate detection

Duplication is handled at two different granularities, because repos and files
drift at different rates.

**Whole subtrees** are skipped only on exact evidence:

1. an explicit `# rag:project` directive, or
2. another registered project whose `repo_path` is nested under this repo —
   literally the same files, so containment alone is proof.

A submodule that merely *shares an origin url* with a registered project is
reported in the log, never auto-skipped. A submodule is pinned to one commit
while a working clone of the same repo moves with every push, so the two are
near-never at the same revision; gating on revision equality would fire almost
never and warn constantly. Skipping such a subtree means accepting the other
checkout's revision, which is a judgement call — so it takes the directive.

**Individual chunks** dedupe on a blake2b hash of their text, recorded as
`chash` at index time. Identical code collapses to one hit no matter which
checkout it came from, while genuinely diverged code stays visible from both.
This is what makes continuously-developed sibling checkouts behave: the files
that did not change between two revisions stop double-reporting on their own.
Indexes built before chunk hashing fall back to the old path/line key.

`origin_url`/`head_sha` are recorded in `~/.rag_faiss/projects.json` during
indexing and used for the advisory message.

A claim naming an unregistered project, or one whose `repo_path` no longer
exists, is refused with a warning and the subtree indexed here — a typo
degrades to "indexed twice", never to "silently missing".

Other tools that scan the same tree can ask for the claims directly:

```bash
python rag_service.py --claims <repo> --json    # {"claims": {...}, "warnings": [...]}
```

`graphkit.py detect` uses exactly this to keep a submodule out of the graph when
another rag project already indexes it (`--no-rag-excludes` to override).

Self-check: `python test_ragconfig.py`.
