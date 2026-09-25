# RAG_SERVICE — setup & reproduce

The full local code-RAG + knowledge-graph stack: a FAISS/BM25 retrieval daemon,
its Claude MCP bridge, the `graphkit` graph pipeline, and the nvim completion
wiring. This file is the **single source of truth** for what the stack depends on
and how to stand it up from scratch. The `ragkit` skill (`~/.claude/skills/ragkit/`)
operates the running stack and points back here.

## What's in the box

| File | Role |
|---|---|
| `rag_service.py` | Core: per-project FAISS + BM25 + tree-sitter index; runs as a Unix-socket **daemon** (no args) or a one-shot **CLI** (with args). |
| `rag_mcp_server.py` | MCP (stdio) bridge — exposes 7 tools to Claude, talks to the daemon over the socket. |
| `rag-indexer.service` | user-scoped systemd unit that supervises the daemon. |
| `graphkit.py` | Canned `graphify` pipeline (see `GRAPHKIT.md`). Runs under the graphify interpreter, **not** this venv. |
| `handoff.md` | nvim minuet ↔ Ollama FIM completion wiring — currently **BLOCKED** (see that file). |

## Architecture (3 layers)

```
  Layer 3  Claude ──MCP(stdio)──┐         nvim minuet ──nc─┐      /graphify /graphrag
  (integ)                       │                          │        (skills → graphkit.py)
                                ▼                          ▼
  Layer 1  rag_service.py daemon  ◄── Unix socket ~/.rag_faiss/query.sock
  (runtime)        │  store ~/.rag_faiss/<project>/{index.faiss,meta.pkl,symbols.json}
                   │  registry ~/.rag_faiss/projects.json
                   ▼
           Ollama (embeddings)  ── nomic-embed-text, Vulkan iGPU accel
```

## Dependency matrix

### Layer 1 — system / runtime
| Dependency | What / why | Verify |
|---|---|---|
| **Ollama** (system service) | Serves embeddings on `http://localhost:11434`. | `systemctl is-active ollama` |
| **Vulkan drop-in** | `/etc/systemd/system/ollama.service.d/vulkan.conf` → `Environment=OLLAMA_VULKAN=1`. nomic is ~1ms/char on CPU, ~0.3ms/char on the Intel iGPU — without this it's painfully slow. | `cat` the file |
| **`nomic-embed-text`** model | The embedder (768-dim). **Required.** | `ollama list` |
| **`qwen2.5-coder:3b-base`** model | nvim FIM completion model. Optional (nvim path is blocked). | `ollama list` |
| **`netcat-openbsd`** (`nc`) | nvim calls the socket via `nc -U`. Optional. | `which nc` |
| **systemd (user)** | Supervises the daemon as `rag-indexer.service`. | `systemctl --user status rag-indexer.service` |

### Layer 2 — Python environments (two, separate on purpose)
| Env | Interpreter | Manager | Holds |
|---|---|---|---|
| rag-service | **py ≥ 3.14** (`.venv/`) | `uv sync` (from `pyproject.toml`) | faiss-cpu, mcp[cli], numpy, ollama, pathspec, rank-bm25, tomlkit, tree-sitter + py/js/ts/html grammars, watchdog |
| graphify | **py 3.12** (`~/.local/share/uv/tools/graphifyy/`) | `uv tool install graphifyy` (or pipx) | `graphifyy` (pinned 0.8.46) — graphkit imports it |

> They are kept apart deliberately: graphkit must run under the graphify interpreter, never this venv. The graphify skill caches its interpreter path at `<repo>/graphify-out/.graphify_python`.

### Layer 3 — integration
| Dependency | What / why |
|---|---|
| **Claude MCP registration** | `rag_service` stdio server: `uv run --directory ~/RAG_SERVICE rag_mcp_server.py`. Currently project-scoped in `~/.claude.json`. Tools: `rag_query`, `rag_index`, `rag_index_status`, `rag_list_projects`, `rag_delete_project`, `rag_symbol`, `rag_expand`. |
| **nvim minuet** | `~/.config/nvim/lua/plugins/AI.lua` → socket legacy protocol. **BLOCKED** — see `handoff.md`. |
| **Skills** | `graphify`, `graphrag` (both call `graphkit.py` by path), and `ragkit` (operates this stack). |

## Reproduce from scratch

### 1. System layer
```bash
# Ollama (if absent): https://ollama.com/download — installs ollama.service
systemctl enable --now ollama

# Vulkan accel for the Intel iGPU (skip if no iGPU / using CPU)
sudo mkdir -p /etc/systemd/system/ollama.service.d
printf '[Service]\nEnvironment=OLLAMA_VULKAN=1\n' | sudo tee /etc/systemd/system/ollama.service.d/vulkan.conf
sudo systemctl daemon-reload && sudo systemctl restart ollama

# Models
ollama pull nomic-embed-text          # required — the embedder
ollama pull qwen2.5-coder:3b-base     # optional — nvim FIM

# netcat for nvim (optional)
sudo apt install netcat-openbsd
```

### 2. Python — rag-service venv
```bash
cd ~/RAG_SERVICE
uv sync                                # creates .venv (py>=3.14) from pyproject.toml
```

### 3. Python — graphify (for graphkit / graphify / graphrag)
```bash
uv tool install graphifyy             # or: pipx install graphifyy  (py3.12)
graphify --version                     # sanity
```

### 4. Daemon (systemd user unit)
```bash
cp ~/RAG_SERVICE/rag-indexer.service ~/.config/systemd/user/rag-indexer.service
systemctl --user daemon-reload
systemctl --user enable --now rag-indexer.service
systemctl --user status rag-indexer.service     # → active (running)
```
Bare `rag_service.py` (no args) = socket-server/daemon mode. Indexing runs in a
background thread inside the daemon; it self-schedules (idle-gated, nightly-ish
via the cooldown knobs below).

### 5. Claude MCP registration
```bash
# user scope (recommended for fresh installs — every project gets it):
claude mcp add -s user rag_service -- uv run --directory ~/RAG_SERVICE rag_mcp_server.py
# or local scope (per-project, matches the current setup):
cd ~/RAG_SERVICE && claude mcp add rag_service -- uv run --directory ~/RAG_SERVICE rag_mcp_server.py
claude mcp list                                  # → rag_service ... ✔ Connected
```

### 6. Index your first project
```bash
# via MCP (preferred): rag_index(repo_path="<abs path>", project="<id>")
# or CLI:
~/RAG_SERVICE/.venv/bin/python rag_service.py --index --repo-path <abs path> --project <id>
```

### 7. nvim completions (optional, BLOCKED)
See `handoff.md` — the AI.lua wiring is in place but qwen FIM returns prose, not
code. Resume from the hypotheses there before relying on it.

## Verify (smoke tests)
```bash
systemctl is-active ollama                                   # active
ollama list | grep nomic-embed-text                          # present
systemctl --user is-active rag-indexer.service               # active
test -S ~/.rag_faiss/query.sock && echo "socket ok"          # socket ok
claude mcp list                                              # rag_service ✔
~/RAG_SERVICE/.venv/bin/python rag_service.py --list-projects # registry dump
graphify --version                                          # graphify ok
```

## Environment knobs (`RAG_*`, read by rag_service.py)

| Var | Default | Meaning |
|---|---|---|
| `RAG_SOCKET` | `~/.rag_faiss/query.sock` | daemon socket path |
| `RAG_EMBED_MODEL` | `nomic-embed-text` | Ollama embedding model (must match what a project was indexed with) |
| `RAG_TARGET_FILE_EXT` | `.py,.html,.js,.ts,.tsx` | comma-separated (systemd `Environment=` can't take unquoted spaces) |
| `RAG_SKIP_DIRS` | built-in set | dirs to skip when walking |
| `RAG_REPO_PATH` | cwd | repo to index for `--index` |
| `RAG_EMBED_MAX_CHARS` | `8000` | truncate before embedding |
| `RAG_MAX_FILE_BYTES` | `200K` | skip files larger than this |
| `RAG_IDLE_MS` | 10min | X11 idle needed before an unforced index run |

## Operating notes
- Store + registry live at `~/.rag_faiss/`. Project auto-resolves from cwd by
  longest-prefix match against each project's `repo_path`; queries also fan into
  every project in `depends_on` and merge by RRF.
- Manage the daemon **only** via `systemctl --user` — direct `kill` desyncs systemd.
- Two wire formats on the one socket: legacy nvim `{"query","cwd","k"}` → text;
  JSON-RPC `{"cmd","args"}\n` → `{"ok",...}\n` for MCP/everything else.
- Graph state (`graphify-out/`) lives **in each repo**, not centrally — cd into a
  repo to build/query its graph. See `GRAPHKIT.md`.
