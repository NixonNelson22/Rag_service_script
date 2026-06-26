#!/usr/bin/env python3
"""Per-project code RAG: FAISS + BM25 + tree-sitter symbol chunking."""
from __future__ import annotations

import argparse
import bisect
import ctypes
import json
import logging
import os
import pickle
import re
import socket
import threading
import time
from pathlib import Path

import faiss
import numpy as np
import ollama
import pathspec
import shutil
from rank_bm25 import BM25Okapi

import tree_sitter_html
import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Parser

# ---------- config ----------
ROOT_DIR = Path.home() / ".rag_faiss"
REGISTRY_PATH = ROOT_DIR / "projects.json"
SOCKET_PATH = Path(os.environ.get("RAG_SOCKET", str(ROOT_DIR / "query.sock")))

EMBED_MODEL = os.environ.get("RAG_EMBED_MODEL", "nomic-embed-text")
EMBED_MAX_CHARS = int(os.environ.get("RAG_EMBED_MAX_CHARS", "8000"))

CHUNK_SIZE_FALLBACK = int(os.environ.get("RAG_CHUNK_SIZE", "480"))
CHUNK_STRIDE_FALLBACK = int(os.environ.get("RAG_CHUNK_STRIDE", "400"))
SYMBOL_MIN_LINES = int(os.environ.get("RAG_SYMBOL_MIN_LINES", "2"))
SYMBOL_MAX_CHARS = int(os.environ.get("RAG_SYMBOL_MAX_CHARS", "2000"))

MAX_CHUNKS = int(os.environ.get("RAG_MAX_CHUNKS", "50000"))
CHECKPOINT_EVERY = int(os.environ.get("RAG_CHECKPOINT_EVERY", "500"))
PROGRESS_EVERY = int(os.environ.get("RAG_PROGRESS_EVERY", "50"))
MAX_FILE_BYTES = int(os.environ.get("RAG_MAX_FILE_BYTES", str(200 * 1024)))
MAX_CHUNKS_PER_FILE = int(os.environ.get("RAG_MAX_CHUNKS_PER_FILE", "200"))

IDLE_THRESHOLD_MS = int(os.environ.get("RAG_IDLE_MS", str(10 * 60 * 1000)))
COOLDOWN_SUCCESS_SEC = int(os.environ.get("RAG_COOLDOWN_SEC", str(24 * 60 * 60)))
COOLDOWN_RETRY_SEC = int(os.environ.get("RAG_RETRY_SEC", str(60 * 60)))
DAEMON_POLL_SEC = int(os.environ.get("RAG_POLL_SEC", "60"))

DEFAULT_EXTS = (".py", ".html", ".js", ".ts", ".tsx", ".yaml", ".yml", ".toml")
DEFAULT_SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "dist", "build",
    "__pycache__", ".next", ".cache", "site-packages", "target",
    "_build", "_static", "_sources", "coverage", "htmlcov",
    ".tox", ".mypy_cache", ".pytest_cache", ".min.js",
}


def _parse_env_list(val, default):
    if val is None:
        return list(default)
    return [v.strip() for v in val.replace(",", " ").split() if v.strip()]


CODE_EXTS = tuple(_parse_env_list(os.environ.get("RAG_TARGET_FILE_EXT"), DEFAULT_EXTS))
SKIP_DIRS = set(_parse_env_list(os.environ.get("RAG_SKIP_DIRS"), list(DEFAULT_SKIP_DIRS)))

ROOT_DIR.mkdir(parents=True, exist_ok=True)

# ---------- logging ----------
handler = logging.FileHandler(Path(__file__).parent / "rag.log")
handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
handler.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO, handlers=[handler])
for noisy in ("httpx", "httpcore", "urllib3"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


# ---------- X11 idle detection ----------
class _XScreenSaverInfo(ctypes.Structure):
    _fields_ = [
        ("window", ctypes.c_ulong),
        ("state", ctypes.c_int),
        ("kind", ctypes.c_int),
        ("til_or_since", ctypes.c_ulong),
        ("idle", ctypes.c_ulong),
        ("event_mask", ctypes.c_ulong),
    ]


_libX11 = None
_libXss = None
_display = None
_x_warned = False


def _load_x_libs():
    global _libX11, _libXss
    if _libX11 is not None and _libXss is not None:
        return True
    try:
        _libX11 = ctypes.CDLL("libX11.so.6")
        _libXss = ctypes.CDLL("libXss.so.1")
    except OSError as e:
        logging.debug(f"X11 libraries unavailable: {e}")
        return False
    _libX11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    _libX11.XOpenDisplay.restype = ctypes.c_void_p
    _libX11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    _libX11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    _libX11.XDefaultRootWindow.restype = ctypes.c_ulong
    _libXss.XScreenSaverQueryInfo.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XScreenSaverInfo)
    ]
    _libXss.XScreenSaverQueryInfo.restype = ctypes.c_int
    return True


def _get_display():
    global _display, _x_warned
    if _display:
        return _display
    if not os.environ.get("DISPLAY"):
        if not _x_warned:
            logging.debug("DISPLAY unset; idle detection disabled")
            _x_warned = True
        return None
    if not _load_x_libs():
        return None
    _display = _libX11.XOpenDisplay(None)
    if not _display:
        if not _x_warned:
            logging.debug("XOpenDisplay failed; idle detection disabled")
            _x_warned = True
        return None
    return _display


def get_idle_ms():
    dpy = _get_display()
    if not dpy:
        return None
    root = _libX11.XDefaultRootWindow(dpy)
    info = _XScreenSaverInfo()
    if not _libXss.XScreenSaverQueryInfo(dpy, root, ctypes.byref(info)):
        return None
    return int(info.idle)


def is_idle() -> bool:
    ms = get_idle_ms()
    return ms is not None and ms >= IDLE_THRESHOLD_MS


# ---------- ignore files (gitignore / ragignore) ----------
IGNORE_FILES = (".gitignore", ".ragignore", ".ignore")


def load_ignore_spec(repo_root: Path) -> pathspec.PathSpec:
    """Collect patterns from every .gitignore/.ragignore/.ignore beneath repo_root.

    Patterns from nested files are made relative to repo_root by prefixing
    the directory path, so they match the same files git would ignore.
    """
    patterns: list[str] = ["/.git/"]  # always skip .git regardless of file
    if not repo_root.is_dir():
        return pathspec.PathSpec.from_lines("gitwildmatch", patterns)

    for dirpath, dirnames, filenames in os.walk(str(repo_root)):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        rel_dir = Path(dirpath).resolve().relative_to(repo_root.resolve())
        rel_prefix = "" if str(rel_dir) == "." else (str(rel_dir).replace(os.sep, "/") + "/")
        for fname in IGNORE_FILES:
            if fname not in filenames:
                continue
            try:
                text = (Path(dirpath) / fname).read_text(errors="ignore")
            except Exception:
                continue
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                negate = line.startswith("!")
                body = line[1:] if negate else line
                if not rel_prefix:
                    rebased = body
                elif body.startswith("/"):
                    # anchored to gitignore's dir
                    rebased = rel_prefix + body[1:]
                elif "/" in body.rstrip("/"):
                    # contains a slash mid-pattern: anchored to gitignore's dir
                    rebased = rel_prefix + body
                else:
                    # bare pattern: matches at any depth under gitignore's dir
                    rebased = rel_prefix + "**/" + body
                patterns.append(("!" if negate else "") + rebased)
    return pathspec.PathSpec.from_lines("gitwildmatch", patterns)


def is_ignored(spec: pathspec.PathSpec, repo_root: Path, path: Path,
               is_dir: bool = False) -> bool:
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return False
    s = str(rel).replace(os.sep, "/")
    if is_dir and not s.endswith("/"):
        s += "/"
    return spec.match_file(s)


# ---------- registry ----------
def load_registry() -> dict:
    if not REGISTRY_PATH.exists():
        return {}
    try:
        return json.loads(REGISTRY_PATH.read_text())
    except Exception as e:
        logging.error(f"Registry read failed: {e}")
        return {}


def save_registry(reg: dict):
    tmp = REGISTRY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(reg, indent=2, sort_keys=True))
    tmp.replace(REGISTRY_PATH)


def slug(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_").lower()
    return s or "project"


def derive_project_name(repo_path: Path) -> str:
    return slug(repo_path.resolve().name)


def db_dir(project: str) -> Path:
    p = ROOT_DIR / project
    p.mkdir(parents=True, exist_ok=True)
    return p


def resolve_project(cwd: Path | None = None) -> str | None:
    cwd = Path(cwd or os.getcwd()).resolve()
    reg = load_registry()
    best = None
    best_len = -1
    for name, info in reg.items():
        rp_str = info.get("repo_path")
        if not rp_str:
            continue
        try:
            rp = Path(rp_str).resolve()
        except Exception:
            continue
        if cwd == rp or rp in cwd.parents:
            if len(str(rp)) > best_len:
                best = name
                best_len = len(str(rp))
    return best


# ---------- embedding ----------
def truncate_for_embed(text: str) -> str:
    t = (text or "").strip()
    if len(t) > EMBED_MAX_CHARS:
        t = t[:EMBED_MAX_CHARS]
    return t


def l2_normalize(vec: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(vec)
    if n == 0:
        return vec
    return vec / n


def embed_one(text: str) -> np.ndarray | None:
    t = truncate_for_embed(text)
    if not t:
        return None
    resp = ollama.embeddings(model=EMBED_MODEL, prompt=t)
    v = np.array(resp["embedding"], dtype=np.float32)
    return l2_normalize(v)


# ---------- tree-sitter ----------
_LANG_CACHE: dict[str, Language] = {}


def _lang_name_for_ext(ext: str) -> str:
    return {
        ".py": "python",
        ".html": "html",
        ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
        ".ts": "typescript",
        ".tsx": "tsx",
    }.get(ext, "")


def _get_lang(ext: str) -> Language | None:
    name = _lang_name_for_ext(ext)
    if not name:
        return None
    if name in _LANG_CACHE:
        return _LANG_CACHE[name]
    if name == "python":
        lang = Language(tree_sitter_python.language())
    elif name == "html":
        lang = Language(tree_sitter_html.language())
    elif name == "javascript":
        lang = Language(tree_sitter_javascript.language())
    elif name == "typescript":
        lang = Language(tree_sitter_typescript.language_typescript())
    elif name == "tsx":
        lang = Language(tree_sitter_typescript.language_tsx())
    else:
        return None
    _LANG_CACHE[name] = lang
    return lang


FUNC_TYPES = {
    "python": {"function_definition"},
    "javascript": {"function_declaration", "method_definition", "generator_function_declaration"},
    "typescript": {"function_declaration", "method_definition", "generator_function_declaration"},
    "tsx": {"function_declaration", "method_definition", "generator_function_declaration"},
    "html": set(),
}
CLASS_TYPES = {
    "python": {"class_definition"},
    "javascript": {"class_declaration"},
    "typescript": {"class_declaration", "interface_declaration", "type_alias_declaration"},
    "tsx": {"class_declaration", "interface_declaration", "type_alias_declaration"},
    "html": set(),
}
# In Python a decorated function shows as decorated_definition wrapping function_definition.
WRAPPER_TYPES = {
    "python": {"decorated_definition"},
    "javascript": set(),
    "typescript": set(),
    "tsx": set(),
    "html": set(),
}


def _node_name(node, src: bytes) -> str:
    try:
        n = node.child_by_field_name("name")
        if n is not None:
            return src[n.start_byte:n.end_byte].decode("utf-8", "replace")
    except Exception:
        pass
    for child in node.children:
        if child.type in ("identifier", "property_identifier", "type_identifier"):
            return src[child.start_byte:child.end_byte].decode("utf-8", "replace")
    return ""


def _unwrap_decorated(node, lang_name: str):
    if node.type in WRAPPER_TYPES.get(lang_name, set()):
        for c in node.children:
            if c.type in FUNC_TYPES[lang_name] or c.type in CLASS_TYPES[lang_name]:
                return c
    return node


def _extract_symbols(root, src: bytes, lang_name: str):
    """Yield dicts: {kind, name, line_start, line_end, text}. Methods qualified as Class.method."""
    funcs = FUNC_TYPES.get(lang_name, set())
    classes = CLASS_TYPES.get(lang_name, set())
    wrappers = WRAPPER_TYPES.get(lang_name, set())
    if not funcs and not classes:
        return

    stack = [(root, "")]
    while stack:
        node, parent = stack.pop()
        for child in node.children:
            target = _unwrap_decorated(child, lang_name)
            kind = target.type
            if kind in funcs:
                name = _node_name(target, src) or "<anon>"
                full = f"{parent}.{name}" if parent else name
                yield {
                    "kind": kind,
                    "name": full,
                    "line_start": child.start_point[0] + 1,
                    "line_end": child.end_point[0] + 1,
                    "text": src[child.start_byte:child.end_byte].decode("utf-8", "replace"),
                }
                # don't descend into function body (avoids nested-fn duplication)
            elif kind in classes:
                name = _node_name(target, src) or "<anon>"
                full = f"{parent}.{name}" if parent else name
                cls_text = src[child.start_byte:child.end_byte].decode("utf-8", "replace")
                yield {
                    "kind": kind,
                    "name": full,
                    "line_start": child.start_point[0] + 1,
                    "line_end": child.end_point[0] + 1,
                    "text": cls_text[:1200],
                }
                stack.append((target, full))
            else:
                stack.append((child, parent))


def _char_chunks(path: Path, content: str) -> list[dict]:
    line_starts = [0]
    for ln in content.split("\n"):
        line_starts.append(line_starts[-1] + len(ln) + 1)

    def off_to_line(off: int) -> int:
        i = bisect.bisect_right(line_starts, off) - 1
        return max(1, i + 1)

    chunks = []
    for off in range(0, len(content), CHUNK_STRIDE_FALLBACK):
        chunk = content[off:off + CHUNK_SIZE_FALLBACK]
        if len(chunk.strip()) < 40:
            continue
        ls = off_to_line(off)
        le = off_to_line(min(off + CHUNK_SIZE_FALLBACK - 1, max(0, len(content) - 1)))
        chunks.append({
            "path": str(path),
            "line_start": ls,
            "line_end": le,
            "name": "",
            "kind": "chunk",
            "text": chunk,
        })
    return chunks


def chunk_file(path: Path) -> list[dict]:
    try:
        content = path.read_text(errors="ignore")
    except Exception as e:
        logging.info(f"Skip {path}: {e}")
        return []
    if not content.strip():
        return []

    ext = path.suffix.lower()
    lang = _get_lang(ext)
    lang_name = _lang_name_for_ext(ext)

    if lang is None or not FUNC_TYPES.get(lang_name) and not CLASS_TYPES.get(lang_name):
        return _char_chunks(path, content)

    src = content.encode("utf-8", "replace")
    try:
        parser = Parser(lang)
        tree = parser.parse(src)
    except Exception as e:
        logging.info(f"tree-sitter parse failed for {path}: {e}")
        return _char_chunks(path, content)

    out: list[dict] = []
    seen_ranges: set[tuple[int, int]] = set()
    for sym in _extract_symbols(tree.root_node, src, lang_name):
        if (sym["line_end"] - sym["line_start"] + 1) < SYMBOL_MIN_LINES:
            continue
        key = (sym["line_start"], sym["line_end"])
        if key in seen_ranges:
            continue
        seen_ranges.add(key)
        text = sym["text"]
        if len(text) > SYMBOL_MAX_CHARS:
            text = text[:SYMBOL_MAX_CHARS]
        out.append({
            "path": str(path),
            "line_start": sym["line_start"],
            "line_end": sym["line_end"],
            "name": sym["name"],
            "kind": sym["kind"],
            "text": text,
        })

    if not out:
        return _char_chunks(path, content)
    return out


# ---------- index storage ----------
INDEX_FILE = "index.faiss"
META_FILE = "meta.pkl"
SYMS_FILE = "symbols.json"


def init_index(d: int) -> faiss.Index:
    return faiss.IndexHNSWFlat(d, 32, faiss.METRIC_INNER_PRODUCT)


def save_checkpoint(project: str, index: faiss.Index, chunks: list[dict], symbols: dict):
    d = db_dir(project)
    faiss.write_index(index, str(d / INDEX_FILE))
    with open(d / META_FILE, "wb") as f:
        pickle.dump(chunks, f)
    (d / SYMS_FILE).write_text(json.dumps(symbols))
    # On-disk chunks just changed; drop any BM25 corpus built from the old ones.
    _BM25_CACHE.pop(project, None)


def load_project_data(project: str) -> tuple[faiss.Index | None, list[dict], dict]:
    d = db_dir(project)
    idx_p = d / INDEX_FILE
    meta_p = d / META_FILE
    syms_p = d / SYMS_FILE
    if not idx_p.exists() or not meta_p.exists():
        return None, [], {}
    index = faiss.read_index(str(idx_p))
    with open(meta_p, "rb") as f:
        chunks = pickle.load(f)
    syms = json.loads(syms_p.read_text()) if syms_p.exists() else {}
    return index, chunks, syms


# ---------- indexing ----------
def index_repo(project: str, repo_path: Path, depends_on: list[str], force: bool = False) -> bool:
    if not force and not is_idle():
        logging.info("System not idle - skipping")
        return False

    logging.info(f"Indexing project={project} repo={repo_path} deps={depends_on} model={EMBED_MODEL}")

    ignore_spec = load_ignore_spec(repo_path)
    logging.info(f"Loaded ignore patterns ({len(ignore_spec.patterns)}) from .gitignore/.ragignore/.ignore")

    probe = embed_one("probe")
    if probe is None:
        logging.error("Embedding probe failed. Check Ollama + model.")
        return False
    d = probe.shape[0]
    index = init_index(d)
    chunks: list[dict] = []
    symbols: dict[str, list[dict]] = {}
    total = 0

    for root, dirnames, files in os.walk(str(repo_path), topdown=True):
        if (not force) and not is_idle():
            logging.info("User active - stopping")
            save_checkpoint(project, index, chunks, symbols)
            return False
        root_p = Path(root)
        dirnames[:] = [
            dd for dd in dirnames
            if dd not in SKIP_DIRS
            and not is_ignored(ignore_spec, repo_path, root_p / dd, is_dir=True)
        ]
        if files:
            logging.info(f"Scanning {root} ({len(files)} files)")
        for f in files:
            if total >= MAX_CHUNKS:
                logging.info("Max chunks reached - stopping")
                save_checkpoint(project, index, chunks, symbols)
                _update_registry(project, repo_path, depends_on, d, total)
                return True
            if not f.endswith(CODE_EXTS):
                continue
            p = Path(root) / f
            if is_ignored(ignore_spec, repo_path, p):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size > MAX_FILE_BYTES:
                logging.info(f"Skip {p} ({st.st_size} bytes > {MAX_FILE_BYTES})")
                continue

            file_chunks = chunk_file(p)
            if len(file_chunks) > MAX_CHUNKS_PER_FILE:
                logging.info(f"Cap {p}: {len(file_chunks)} -> {MAX_CHUNKS_PER_FILE} chunks")
                file_chunks = file_chunks[:MAX_CHUNKS_PER_FILE]
            for ch in file_chunks:
                ch["mtime"] = st.st_mtime
            added_for_file = 0
            for ch in file_chunks:
                if total >= MAX_CHUNKS:
                    break
                try:
                    v = embed_one(ch["text"])
                    if v is None:
                        continue
                    index.add(v.reshape(1, -1))
                    chunks.append(ch)
                    if ch["name"]:
                        leaf = ch["name"].rsplit(".", 1)[-1]
                        symbols.setdefault(leaf, []).append({
                            "path": ch["path"],
                            "line_start": ch["line_start"],
                            "line_end": ch["line_end"],
                            "kind": ch["kind"],
                            "full": ch["name"],
                        })
                    total += 1
                    added_for_file += 1
                    if total % PROGRESS_EVERY == 0:
                        logging.info(f"Progress: {total} chunks")
                    if total % CHECKPOINT_EVERY == 0:
                        save_checkpoint(project, index, chunks, symbols)
                        logging.info(f"Checkpoint: {total} chunks")
                except Exception as e:
                    logging.info(f"Skip chunk {p}:{ch.get('line_start')}: {e}")
                    continue
            if added_for_file:
                logging.info(f"  + {added_for_file} chunks from {p.name}")

    save_checkpoint(project, index, chunks, symbols)
    _update_registry(project, repo_path, depends_on, d, total)
    logging.info(f"Completed indexing {project}: {total} chunks")
    return True


def _update_registry(project: str, repo_path: Path, depends_on: list[str], dim: int, count: int):
    reg = load_registry()
    reg[project] = {
        "repo_path": str(repo_path.resolve()),
        "depends_on": depends_on,
        "embed_model": EMBED_MODEL,
        "embed_dim": dim,
        "chunk_count": count,
        "updated_at": int(time.time()),
    }
    save_registry(reg)


# ---------- hybrid query ----------
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*|[0-9]+")


def tokenize(s: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(s)]


_BM25_CACHE: dict[str, tuple[BM25Okapi, list[list[str]]]] = {}


def _get_bm25(project: str, chunks: list[dict]) -> BM25Okapi:
    if project in _BM25_CACHE and len(_BM25_CACHE[project][1]) == len(chunks):
        return _BM25_CACHE[project][0]
    corpus = [tokenize(c["text"] + " " + c.get("name", "")) for c in chunks]
    bm = BM25Okapi(corpus)
    _BM25_CACHE[project] = (bm, corpus)
    return bm


def _search_project(project: str, qv: np.ndarray, q_tokens: list[str], k_vec: int, k_bm25: int):
    index, chunks, _ = load_project_data(project)
    if index is None or not chunks:
        return []
    nq = min(k_vec, len(chunks))
    D, I = index.search(qv.reshape(1, -1), nq)
    faiss_ranked = []
    for rank, (i, score) in enumerate(zip(I[0], D[0])):
        if i == -1 or i >= len(chunks):
            continue
        faiss_ranked.append((int(i), float(score), rank))

    bm_ranked: list[tuple[int, float, int]] = []
    if q_tokens:
        bm = _get_bm25(project, chunks)
        bm_scores = bm.get_scores(q_tokens)
        top = np.argsort(-bm_scores)[:k_bm25]
        for rank, i in enumerate(top):
            if bm_scores[i] <= 0:
                continue
            bm_ranked.append((int(i), float(bm_scores[i]), rank))

    K = 60
    rrf: dict[int, float] = {}
    for i, _, rank in faiss_ranked:
        rrf[i] = rrf.get(i, 0.0) + 1.0 / (K + rank)
    for i, _, rank in bm_ranked:
        rrf[i] = rrf.get(i, 0.0) + 1.0 / (K + rank)

    faiss_score = {i: s for i, s, _ in faiss_ranked}
    bm_score = {i: s for i, s, _ in bm_ranked}
    out = []
    for i, score in rrf.items():
        c = dict(chunks[i])
        c["rrf"] = score
        c["vec_score"] = faiss_score.get(i, 0.0)
        c["bm25_score"] = bm_score.get(i, 0.0)
        c["project"] = project
        out.append((score, c))
    return out


def _annotate_freshness(hits: list[dict]) -> None:
    """Mark hits whose source file changed since indexing.

    Sets hit["stale"]=True (with a reason) when the file's current mtime is
    newer than the mtime captured at index time, or the file is gone. Line
    numbers and text on a stale hit can no longer be trusted - re-read first.
    """
    for h in hits:
        if "error" in h or "mtime" not in h:
            continue
        try:
            current = os.path.getmtime(h["path"])
        except OSError:
            h["stale"] = True
            h["stale_reason"] = "file missing"
            continue
        if current - h["mtime"] > 1.0:
            h["stale"] = True
            h["stale_reason"] = "modified since index"


def query_hits(question: str, k: int = 5, project: str | None = None,
               cwd: Path | None = None) -> list[dict]:
    if project is None:
        project = resolve_project(cwd)
    if project is None:
        return [{"error": f"No registered project for cwd={cwd or os.getcwd()}. "
                          f"Use --list-projects or --index --project NAME first."}]
    reg = load_registry()
    if project not in reg:
        return [{"error": f"Project '{project}' not registered."}]

    qv = embed_one(question)
    if qv is None:
        return [{"error": "Empty query after truncation."}]
    expected_dim = reg[project].get("embed_dim")
    if expected_dim and qv.shape[0] != expected_dim:
        return [{"error": f"Embedder dim mismatch: query={qv.shape[0]} "
                          f"index={expected_dim} for project '{project}'. "
                          f"Index was built with '{reg[project].get('embed_model')}' "
                          f"but RAG_EMBED_MODEL='{EMBED_MODEL}'. "
                          f"Unset RAG_EMBED_MODEL or set it to match."}]
    q_tokens = tokenize(question)

    projects_to_search = [project] + reg[project].get("depends_on", [])
    all_hits: list[tuple[float, dict]] = []
    for proj in projects_to_search:
        try:
            all_hits.extend(_search_project(proj, qv, q_tokens, k_vec=max(k * 3, 15),
                                            k_bm25=max(k * 3, 15)))
        except Exception as e:
            logging.info(f"Search failed for {proj}: {e}")

    all_hits.sort(key=lambda x: x[0], reverse=True)
    seen = set()
    deduped = []
    for _, hit in all_hits:
        key = (hit["path"], hit["line_start"], hit["line_end"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(hit)
        if len(deduped) >= k:
            break
    _annotate_freshness(deduped)
    return deduped


def format_hits(hits: list[dict]) -> str:
    if not hits:
        return "(no results)"
    if len(hits) == 1 and "error" in hits[0]:
        return f"ERROR: {hits[0]['error']}"
    parts = ["\n--- RAG CONTEXT ---\n"]
    for i, h in enumerate(hits, 1):
        if "error" in h:
            parts.append(f"ERROR: {h['error']}")
            continue
        head = f"[{i}] {h['project']} :: {h['path']}:{h['line_start']}-{h['line_end']}"
        if h.get("name"):
            head += f"  {h['name']} ({h['kind']})"
        head += (f"  rrf={h.get('rrf', 0):.4f}"
                 f"  vec={h.get('vec_score', 0):.3f}"
                 f"  bm25={h.get('bm25_score', 0):.2f}")
        if h.get("stale"):
            head += f"  ⚠STALE({h.get('stale_reason', '?')})"
        parts.append(head + "\n" + h["text"])
    return "\n\n".join(parts)


# ---------- symbol lookup ----------
def lookup_symbol(name: str, project: str | None = None,
                  cwd: Path | None = None, limit: int = 30) -> list[dict]:
    if project is None:
        project = resolve_project(cwd)
    if project is None:
        return []
    reg = load_registry()
    projects_to_search = [project] + reg.get(project, {}).get("depends_on", [])
    needle = name.lower()
    out = []
    for proj in projects_to_search:
        _, _, syms = load_project_data(proj)
        for k, entries in syms.items():
            if needle in k.lower():
                for e in entries:
                    out.append({**e, "match_name": k, "project": proj})
                    if len(out) >= limit:
                        return out
    return out


# ---------- expand to enclosing symbol ----------
def expand_symbol(path: str, line: int) -> dict | None:
    p = Path(path)
    if not p.exists():
        return None
    ext = p.suffix.lower()
    lang = _get_lang(ext)
    if lang is None:
        return None
    lang_name = _lang_name_for_ext(ext)
    targets = FUNC_TYPES.get(lang_name, set()) | CLASS_TYPES.get(lang_name, set())
    if not targets:
        return None

    content = p.read_text(errors="ignore")
    src = content.encode("utf-8", "replace")
    try:
        parser = Parser(lang)
        tree = parser.parse(src)
    except Exception:
        return None

    best = None
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        sl = node.start_point[0] + 1
        el = node.end_point[0] + 1
        if sl <= line <= el and node.type in targets:
            if best is None or (el - sl) < (best.end_point[0] - best.start_point[0]):
                best = node
        for c in node.children:
            stack.append(c)

    if best is None:
        return None
    return {
        "path": str(p),
        "kind": best.type,
        "name": _node_name(best, src) or "",
        "line_start": best.start_point[0] + 1,
        "line_end": best.end_point[0] + 1,
        "text": src[best.start_byte:best.end_byte].decode("utf-8", "replace"),
    }


# ---------- migrate ----------
def migrate_legacy() -> list[str]:
    """Move pre-multiproject files into ~/.rag_faiss/_legacy/."""
    legacy = ROOT_DIR / "_legacy"
    moved = []
    for fname in ("index.faiss", "chunks.npy", "ids.npy", "paths.npy"):
        src = ROOT_DIR / fname
        if src.exists():
            legacy.mkdir(parents=True, exist_ok=True)
            dest = legacy / fname
            src.rename(dest)
            moved.append(fname)
    return moved


# ---------- daemon ----------
# def run_daemon():
#     last_success: dict[str, float] = {}
#     last_attempt: dict[str, float] = {}
#     logging.info(f"RAG daemon running (idle threshold={IDLE_THRESHOLD_MS}ms)")
#     while True:
#         try:
#             now = time.time()
#             reg = load_registry()
#             for project, info in list(reg.items()):
#                 if (now - last_success.get(project, 0)) < COOLDOWN_SUCCESS_SEC:
#                     continue
#                 if (now - last_attempt.get(project, 0)) < COOLDOWN_RETRY_SEC:
#                     continue
#                 if not is_idle():
#                     break
#                 last_attempt[project] = now
#                 rp = Path(info["repo_path"])
#                 if not rp.exists():
#                     logging.warning(f"Repo path missing for {project}: {rp}")
#                     continue
#                 if index_repo(project, rp, info.get("depends_on", []), force=False):
#                     last_success[project] = time.time()
#         except Exception:
#             logging.exception("Daemon loop error")
#         time.sleep(DAEMON_POLL_SEC)

def list_projects_text() -> str:
    reg = load_registry()
    if not reg:
        return "(no projects registered)"
    lines = []
    for name, info in reg.items():
        deps = ",".join(info.get("depends_on", [])) or "-"
        ts = info.get("updated_at", 0)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"
        lines.append(name)
        lines.append(f"  path:    {info.get('repo_path')}")
        lines.append(f"  deps:    {deps}")
        lines.append(f"  model:   {info.get('embed_model', '?')} (dim={info.get('embed_dim', '?')})")
        lines.append(f"  chunks:  {info.get('chunk_count', '?')}")
        lines.append(f"  updated: {when}")
    return "\n".join(lines)


_index_thread: threading.Thread | None = None
_index_lock = threading.Lock()


def start_index_job(repo_path: str, project: str | None,
                    depends_on: list[str] | str | None,
                    include_deps: bool = False) -> str:
    global _index_thread
    if _index_thread is not None and _index_thread.is_alive():
        return "Index job already running."

    rp = Path(repo_path).resolve()
    proj = project or derive_project_name(rp)
    reg = load_registry()
    if isinstance(depends_on, list):
        deps = [d for d in depends_on if d]
    elif isinstance(depends_on, str) and depends_on:
        deps = [d.strip() for d in depends_on.split(",") if d.strip()]
    elif proj in reg:
        deps = reg[proj].get("depends_on", [])
    else:
        deps = []

    # Each job is (project, repo_path, deps). The primary always runs; with
    # include_deps we also reindex its transitive forward-dependency closure,
    # each registered dep using its own stored repo_path. Reverse deps are not
    # reindexed - they read this project's index live at query time.
    jobs = [(proj, rp, deps)]
    skipped: list[str] = []
    if include_deps:
        seen = {proj}
        queue = list(deps)
        while queue:
            dep = queue.pop(0)
            if dep in seen:
                continue
            seen.add(dep)
            info = reg.get(dep)
            if not info or not info.get("repo_path"):
                skipped.append(dep)
                continue
            dep_deps = info.get("depends_on", [])
            jobs.append((dep, Path(info["repo_path"]), dep_deps))
            queue.extend(dep_deps)

    def _run():
        with _index_lock:
            for p, rpath, dps in jobs:
                try:
                    index_repo(p, rpath, dps, force=True)
                except Exception:
                    logging.exception(f"Index job failed for {p}")

    _index_thread = threading.Thread(target=_run, daemon=True)
    _index_thread.start()
    if len(jobs) == 1:
        deps_str = ",".join(deps) or "-"
        msg = f"Index job started: project={proj} repo={rp} deps={deps_str}. Tail rag.log."
    else:
        names = ", ".join(j[0] for j in jobs)
        msg = f"Index job started: reindexing {len(jobs)} projects [{names}]. Tail rag.log."
    if skipped:
        msg += f" Skipped unregistered deps: {', '.join(skipped)}."
    return msg

def delete_project(project: str) -> str:
    try:
        reg = load_registry()
        if project not in reg:
            return f"unknown project: {project}"
        if _index_thread is not None and _index_thread.is_alive():
            return "Index job running - refusing delete. Try again later"
        d = (ROOT_DIR / project).resolve()
        if not d.is_relative_to(ROOT_DIR.resolve()):
            return f"refusing: {d} escapes {ROOT_DIR}"
        info = reg[project]
        if d.exists():
            shutil.rmtree(d)
        del reg[project]
        for other in reg.values():
            deps = other.get("depends_on") or []
            if project in deps:
                other["depends_on"] = [x for x in deps if x != project]
                logging.info(f"removed dependency {project} from {other.get('repo_path', '?')}")
        save_registry(reg)
        _BM25_CACHE.pop(project, None)
        return f"deleted {project}: chunks={info.get('chunk_count', '?')} path={info.get('repo_path', '?')}"
    except Exception as e:
        logging.exception("delete project error")
        return f"ERROR deleting {project}: {e}"


def index_job_status() -> str:
    if _index_thread is not None and _index_thread.is_alive():
        return "running"
    return "idle"


def _read_request(conn) -> dict | None:
    """Read a newline-terminated JSON object from the socket."""
    buf = b""
    while b"\n" not in buf:
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 4 * 1024 * 1024:
            break
    if not buf:
        return None
    line = buf.split(b"\n", 1)[0]
    return json.loads(line.decode("utf-8"))


def _dispatch(cmd: str, args: dict) -> dict:
    """Route a JSON-RPC-style command to the right handler."""
    if cmd == "query":
        cwd = Path(args["cwd"]) if args.get("cwd") else None
        hits = query_hits(
            args.get("question", args.get("query", "")),
            k=args.get("k", 5),
            project=args.get("project"),
            cwd=cwd,
        )
        return {"ok": True, "data": hits}
    if cmd == "symbol":
        cwd = Path(args["cwd"]) if args.get("cwd") else None
        return {"ok": True, "data": lookup_symbol(
            args["name"], project=args.get("project"), cwd=cwd,
            limit=args.get("limit", 30),
        )}
    if cmd == "expand":
        return {"ok": True, "data": expand_symbol(args["path"], int(args["line"]))}
    if cmd == "list_projects":
        return {"ok": True, "data": list_projects_text()}
    if cmd == "index":
        return {"ok": True, "data": start_index_job(
            args["repo_path"], args.get("project"), args.get("depends_on"),
            include_deps=args.get("include_deps", False),
        )}
    if cmd == "index_status":
        return {"ok": True, "data": index_job_status()}
    if cmd == "delete_project":
        return {"ok":True,"data": delete_project(args["project"])}
    return {"ok": False, "error": f"unknown cmd: {cmd}"}


def handle_client(conn):
    """Handle one client request. Supports two protocols:
    - Legacy (Neovim plugin): {"query","cwd","k"} -> formatted text bytes.
    - JSON-RPC:               {"cmd","args"}       -> JSON {ok,data|error}\\n.
    """
    try:
        request = _read_request(conn)
        if request is None:
            return

        if "cmd" in request:
            try:
                resp = _dispatch(request["cmd"], request.get("args") or {})
            except Exception as e:
                logging.exception("dispatch failed")
                resp = {"ok": False, "error": str(e)}
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            return

        # Legacy plain-text query path used by the Neovim plugin.
        query_text = request.get("query", "")
        cwd = Path(request.get("cwd", os.getcwd()))
        k = request.get("k", 5)
        hits = query_hits(query_text, k=k, cwd=cwd)
        conn.sendall(format_hits(hits).encode("utf-8"))
    except Exception as e:
        logging.error(f"Socket handler error: {e}")
        try:
            conn.sendall(f"Error: {str(e)}".encode("utf-8"))
        except OSError:
            pass
    finally:
        conn.close()


def run_socket_server():
    """Main loop for the Unix Socket service."""
    if SOCKET_PATH.exists():
        os.remove(SOCKET_PATH)

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(SOCKET_PATH))
    os.chmod(str(SOCKET_PATH), 0o600)
    server.listen(5)

    logging.info(f"RAG Socket Server listening on {SOCKET_PATH}")

    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle_client, args=(conn,), daemon=True).start()


# ---------- CLI ----------
def cmd_list_projects():
    reg = load_registry()
    if not reg:
        print("(no projects registered)")
        return
    for name, info in reg.items():
        deps = ",".join(info.get("depends_on", [])) or "-"
        ts = info.get("updated_at", 0)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "?"
        print(f"{name}")
        print(f"  path:    {info.get('repo_path')}")
        print(f"  deps:    {deps}")
        print(f"  model:   {info.get('embed_model', '?')} (dim={info.get('embed_dim', '?')})")
        print(f"  chunks:  {info.get('chunk_count', '?')}")
        print(f"  updated: {when}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", action="store_true")
    ap.add_argument("--force", action="store_true", help="ignore idle gate")
    ap.add_argument("--query", type=str)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--project", type=str, default=None)
    ap.add_argument("--depends-on", type=str, default=None,
                    help="comma-separated project names")
    ap.add_argument("--cwd", type=str, default=None,
                    help="working dir used to auto-resolve project")
    ap.add_argument("--repo-path", type=str, default=None,
                    help="override RAG_REPO_PATH for --index")
    ap.add_argument("--list-projects", action="store_true")
    ap.add_argument("--migrate", action="store_true")
    ap.add_argument("--symbol", type=str, default=None,
                    help="lookup a symbol by name (substring, case-insensitive)")
    ap.add_argument("--expand", type=str, default=None,
                    help="PATH:LINE to expand to enclosing symbol")
    ap.add_argument("--json", action="store_true",
                    help="emit raw JSON instead of formatted output")
    args = ap.parse_args()

    if args.migrate:
        moved = migrate_legacy()
        print(f"Moved legacy files into ~/.rag_faiss/_legacy/: {moved or '(none)'}")
        return

    if args.list_projects:
        cmd_list_projects()
        return

    if args.index:
        repo_path = Path(args.repo_path or os.environ.get("RAG_REPO_PATH") or os.getcwd()).resolve()
        project = args.project or derive_project_name(repo_path)
        reg = load_registry()
        if args.depends_on is not None:
            deps = [d.strip() for d in args.depends_on.split(",") if d.strip()]
        elif project in reg:
            deps = reg[project].get("depends_on", [])
        else:
            deps = []
        index_repo(project, repo_path, deps, force=args.force or True)
        return

    if args.symbol:
        cwd = Path(args.cwd) if args.cwd else None
        hits = lookup_symbol(args.symbol, project=args.project, cwd=cwd)
        if args.json:
            print(json.dumps(hits, indent=2))
        else:
            if not hits:
                print("(no matches)")
            for h in hits:
                print(f"{h['project']}  {h['full']}  {h['path']}:{h['line_start']}-{h['line_end']} ({h['kind']})")
        return

    if args.expand:
        path, _, line = args.expand.rpartition(":")
        if not path or not line.isdigit():
            print("--expand expects PATH:LINE")
            return
        out = expand_symbol(path, int(line))
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            if out:
                print(f"{out['name']} ({out['kind']}) {out['path']}:{out['line_start']}-{out['line_end']}")
                print(out["text"])
            else:
                print("(no enclosing symbol)")
        return

    if args.query:
        cwd = Path(args.cwd) if args.cwd else None
        hits = query_hits(args.query, k=args.k, project=args.project, cwd=cwd)
        if args.json:
            print(json.dumps(hits, indent=2))
        else:
            print(format_hits(hits))
        return

    ap.print_help()



if __name__ == "__main__":
    # If arguments are passed, run the CLI (indexing, manual queries, etc.)
    import sys
    if len(sys.argv) > 1:
        main()
    else:
        # Otherwise, run the Socket Server
        run_socket_server()
