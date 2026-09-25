#!/usr/bin/env python3
"""Per-project code RAG: FAISS + BM25 + tree-sitter symbol chunking."""
from __future__ import annotations

import argparse
import bisect
import ctypes
import hashlib
import json
import logging
import os
import pickle
import re
import socket
import subprocess
import threading
import time
import tomllib
from pathlib import Path

import faiss
import numpy as np
import ollama
import pathspec
import shutil
from rank_bm25 import BM25Okapi

import tree_sitter_go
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

# `# rag:project <subdir> = <project>` inside a .ragignore claims that subtree
# for another registered project: skip it here, reach it via depends_on instead.
# It lives in a comment so git/ripgrep still read the file as plain gitignore.
CLAIM_RE = re.compile(r"^#\s*rag:project\s+(?P<path>.+?)\s*=\s*(?P<project>[\w-]+)\s*$")


def load_ignore_spec(repo_root: Path) -> tuple[pathspec.PathSpec, dict[str, str]]:
    """Collect patterns from every .gitignore/.ragignore/.ignore beneath repo_root.

    Patterns from nested files are made relative to repo_root by prefixing
    the directory path, so they match the same files git would ignore.

    Returns (spec, claims) where claims maps a repo-root-relative directory to
    the project that already indexes it (see CLAIM_RE).
    """
    patterns: list[str] = ["/.git/"]  # always skip .git regardless of file
    claims: dict[str, str] = {}
    if not repo_root.is_dir():
        return pathspec.PathSpec.from_lines("gitwildmatch", patterns), claims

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
                if not line:
                    continue
                if line.startswith("#"):
                    m = CLAIM_RE.match(line)
                    if m:
                        sub = m.group("path").strip("/")
                        claims[rel_prefix + sub] = m.group("project")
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
    return pathspec.PathSpec.from_lines("gitwildmatch", patterns), claims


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


# ---------- per-project config (.ragconfig.toml) ----------
CONFIG_FILE = ".ragconfig.toml"


def load_repo_config(repo_root: Path) -> dict:
    """Per-project indexer knobs, falling back to the env-derived globals.

    extensions     - replaces the global list outright. An entry starting with
                     a dot is an extension, matched case-insensitively
                     (".go"). An entry WITHOUT a dot is a literal filename,
                     matched exactly ("Dockerfile", "Makefile") - the only way
                     to index an extensionless file, and never inferred.
    skip_dirs      - UNION with the defaults; a config can add skips, never
                     un-skip .git/node_modules/site-packages
    max_file_bytes - per-file size cap
    """
    cfg = {}
    p = repo_root / CONFIG_FILE
    if p.is_file():
        try:
            cfg = tomllib.loads(p.read_text())
        except Exception as e:
            logging.error(f"{p}: unparseable, falling back to defaults: {e}")
            cfg = {}
    raw_exts = cfg.get("extensions")
    if raw_exts:
        exts = tuple(e.lower() for e in raw_exts if e.startswith("."))
        names = frozenset(e for e in raw_exts if not e.startswith("."))
    else:
        exts, names = CODE_EXTS, frozenset()
    return {
        "extensions": exts,
        "filenames": names,
        "skip_dirs": set(SKIP_DIRS) | set(cfg.get("skip_dirs") or ()),
        "max_file_bytes": int(cfg.get("max_file_bytes") or MAX_FILE_BYTES),
        "source": str(p) if p.is_file() else "defaults",
    }


def wanted(fname: str, exts: tuple[str, ...], names) -> bool:
    """Single definition of 'this file should be indexed', so the config
    generator counts exactly what an index run accepts."""
    return fname.lower().endswith(exts) or fname in names


# Extensions --init-config is willing to propose. An allowlist, not a denylist:
# a repo contains keys, certs, dumps and binaries, and the generator must never
# suggest embedding one of those into a searchable store on the user's behalf.
PROPOSABLE_EXTS = {
    ".py", ".go", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".rs", ".java",
    ".kt", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift",
    ".scala", ".lua", ".sh", ".bash", ".zsh", ".sql", ".proto", ".graphql",
    ".html", ".css", ".scss", ".vue", ".svelte",
    ".md", ".rst", ".txt", ".adoc",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".json", ".tf", ".hcl",
    ".dockerfile", ".mk", ".cmake", ".gradle",
}

# Never named in generated output, not even in the "present but not proposed"
# hint. Suggesting the user index their key material is how a secret ends up in
# a searchable, long-lived store.
SENSITIVE_EXTS = {
    ".env", ".envrc", ".pem", ".key", ".crt", ".cer", ".p12", ".pfx", ".jks",
    ".keystore", ".ppk", ".gpg", ".asc", ".kdbx", ".netrc", ".htpasswd",
    "id_rsa", "id_ed25519", "credentials", "credentials.json", ".secrets",
}

def is_sensitive(name: str) -> bool:
    """True for anything that may hold credentials, by extension OR by name.

    Checked against both buckets the generator prints. `.env` and friends have
    no suffix, so an extension-only test silently lets them through - which is
    how a secret ends up named in a file the user is invited to act on.
    """
    low = name.lower()
    if low in SENSITIVE_EXTS or Path(low).suffix in SENSITIVE_EXTS:
        return True
    return any(low.startswith(stem) for stem in
               (".env", "credential", "secret", "id_rsa", "id_ed25519", ".htpasswd"))

# Directory names worth proposing as skips when present: vendored or generated
# trees that are real text files, so SKIP_DIRS/.gitignore do not already catch
# them, but that add bulk without adding meaning.
PROPOSABLE_SKIPS = ("vendor", "testdata", "third_party", "generated", "gen",
                    "mocks", "fixtures", "migrations", "proto-gen", "swagger")


def scan_repo(repo_root: Path) -> dict:
    """One walk over repo_root under the same ignores AND size cap as an index run.

    Returns {good, other, names, oversize, dirs}. Counts must equal what an
    index run actually accepts, so a generated config can never overstate its
    own coverage: files above max_file_bytes are counted under `oversize`
    instead of their extension, exactly as index_repo skips them.
    """
    from collections import Counter
    spec, explicit = load_ignore_spec(repo_root)
    claims, _ = resolve_claims(repo_root, derive_project_name(repo_root),
                               explicit, load_registry())
    claimed = {(repo_root.resolve() / rel) for rel in claims}
    good: Counter = Counter()
    other: Counter = Counter()
    names: Counter = Counter()
    oversize: Counter = Counter()
    dirs: set[str] = set()
    for root, dirnames, files in os.walk(str(repo_root)):
        root_p = Path(root)
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS
            and (root_p / d).resolve() not in claimed
            and not is_ignored(spec, repo_root, root_p / d, is_dir=True)
        ]
        dirs.update(dirnames)
        for f in files:
            p = root_p / f
            if is_ignored(spec, repo_root, p):
                continue
            ext = p.suffix.lower()
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    oversize[ext or p.name] += 1
                    continue
            except OSError:
                continue
            if not ext:
                names[p.name] += 1          # never proposed; reported only
            elif ext in PROPOSABLE_EXTS:
                good[ext] += 1
            else:
                other[ext] += 1
    return {"good": dict(good), "other": dict(other), "names": dict(names),
            "oversize": dict(oversize), "dirs": dirs}


def generate_config(repo_root: Path) -> str:
    """Render a .ragconfig.toml reflecting what this repo actually contains."""
    scan = scan_repo(repo_root)
    good, other, dirs = scan["good"], scan["other"], scan["dirs"]
    ranked = sorted(good.items(), key=lambda kv: (-kv[1], kv[0]))
    width = max((len(e) for e, _ in ranked), default=6) + 3

    lines = [
        f"# .ragconfig.toml - generated for {repo_root.name} on "
        f"{time.strftime('%Y-%m-%d')} by `rag_service.py --init-config`.",
        "# Counts are files seen at generation time, after .gitignore/.ragignore",
        "# and the built-in skip dirs. Edit freely; nothing re-generates it.",
        "",
    ]
    if ranked:
        lines.append("extensions = [")
        for ext, n in ranked:
            kind = "symbols" if _lang_name_for_ext(ext) else "char windows"
            lines.append(f'    {(chr(34) + ext + chr(34) + ","):<{width}} '
                         f'# {n:>5} file{"s" if n != 1 else " "}  ({kind})')
        lines.append("]")
    else:
        lines.append("# No recognised source files found; leaving extensions unset")
        lines.append("# means the daemon's RAG_TARGET_FILE_EXT default applies.")

    skipped = sorted((e, n) for e, n in other.items()
                     if n > 1 and not is_sensitive(e))
    if skipped:
        lines += ["",
                  "# Present but NOT proposed - add any you want indexed. Left out",
                  "# because they are not known-text source (binaries, lockfiles,",
                  "# dumps, generated manifests):"]
        row = "  ".join(f"{e}({n})" for e, n in sorted(skipped, key=lambda kv: -kv[1])[:14])
        lines.append(f"#   {row}")

    present = [d for d in PROPOSABLE_SKIPS if d in dirs]
    if any(not is_sensitive(n) for n in scan["names"]):
        top = sorted(((n, c) for n, c in scan["names"].items()
                      if not is_sensitive(n)), key=lambda kv: -kv[1])[:10]
        lines += ["",
                  "# Files with no extension, found but NOT proposed. Add any you want",
                  "# indexed by exact filename (an entry with no leading dot is matched",
                  "# as a literal name, not an extension):",
                  "#   " + "  ".join(f"{n}({c})" for n, c in top)]
    if scan["oversize"]:
        n = sum(scan["oversize"].values())
        worst = "  ".join(f"{e}({c})" for e, c in
                          sorted(scan["oversize"].items(), key=lambda kv: -kv[1])[:8])
        lines += ["",
                  f"# {n} file(s) exceed max_file_bytes ({MAX_FILE_BYTES}) and are NOT",
                  f"# counted above, because indexing skips them too: {worst}",
                  "# Raise max_file_bytes below if you need them."]

    lines += ["",
              "# Directory names to skip, UNIONed with the built-ins (this can only",
              "# add; it cannot un-skip .git, node_modules, .venv, ...)."]
    if present:
        lines.append("# Found in this repo - uncomment what is noise to you:")
        lines.append(f'# skip_dirs = {json.dumps(present)}')
    else:
        lines.append('# skip_dirs = ["vendor", "testdata"]')

    lines += ["", f"# Per-file size cap in bytes. Default {MAX_FILE_BYTES}.",
              f"# max_file_bytes = {MAX_FILE_BYTES}"]

    _, claim_warnings = resolve_claims(repo_root, derive_project_name(repo_root),
                                       load_ignore_spec(repo_root)[1], load_registry())
    if claim_warnings:
        lines += ["", "# ---------------------------------------------------------------",
                  "# Overlap detected with another rag project. These belong in",
                  "# .ragignore, NOT here:"]
        for w in claim_warnings:
            lines.append(f"#   {w}")
    return "\n".join(lines) + "\n"


# ---------- duplicate detection ----------
# Two checkouts of one repo drift apart commit by commit, but most files in
# them stay byte-identical. Hashing chunk text makes dedup a per-chunk question
# instead of a per-repo one: unchanged code collapses to a single hit wherever
# it lives, while genuinely diverged code stays visible from both checkouts.
CHASH_KEY = "chash"


def chunk_hash(text: str) -> str:
    return hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=12).hexdigest()


def _git(cwd: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(("git", "-C", str(cwd)) + args,
                           capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    out = r.stdout.strip()
    return out if r.returncode == 0 and out else None


def git_identity(repo_root: Path) -> tuple[str | None, str | None]:
    """(origin url, HEAD sha) - the pair that proves two checkouts hold the same code.

    The url alone only proves "same repo". Two checkouts of one repo pinned at
    different commits are different code, so the sha is the part that licenses
    a skip.
    """
    return _git(repo_root, "remote", "get-url", "origin"), _git(repo_root, "rev-parse", "HEAD")


def submodules(repo_root: Path) -> list[tuple[str, str]]:
    """[(path relative to repo_root, declared url)] from .gitmodules."""
    gm = repo_root / ".gitmodules"
    if not gm.is_file():
        return []
    out = _git(repo_root, "config", "--file", str(gm),
               "--get-regexp", r"^submodule\..*\.(path|url)$")
    if not out:
        return []
    paths: dict[str, str] = {}
    urls: dict[str, str] = {}
    for line in out.splitlines():
        key, _, val = line.partition(" ")
        name = key[len("submodule."):].rsplit(".", 1)[0]
        (paths if key.endswith(".path") else urls)[name] = val.strip()
    return [(paths[n], urls[n]) for n in sorted(paths) if n in urls]


def resolve_claims(repo_root: Path, project: str, explicit: dict[str, str],
                   reg: dict) -> tuple[dict[str, str], list[str]]:
    """Subtrees to skip because another registered project already indexes them.

    Only two things claim a subtree, both exact:
      1. an explicit `# rag:project` claim from .ragignore
      2. a registered repo_path nested under repo_root - literally the same
         files, so containment alone is proof

    A submodule sharing an origin url with a registered project is reported,
    never auto-claimed. Two checkouts of one repo are near-never at the same
    commit - a submodule is pinned while a working clone moves every commit -
    so a revision-equality test would fire approximately never and warn
    constantly. Overlapping content is handled per-chunk at query time
    instead (see CHASH_KEY); skipping a whole subtree is a deliberate call
    the directive makes, because it means accepting the other checkout's
    revision.
    """
    claims: dict[str, str] = {}
    warnings: list[str] = []
    root = repo_root.resolve()

    for rel, name in explicit.items():
        info = reg.get(name)
        if not info:
            warnings.append(f"{rel}: claims unregistered project '{name}' - indexing it here")
            continue
        if not Path(info.get("repo_path", "")).is_dir():
            warnings.append(f"{rel}: project '{name}' repo_path is gone "
                            f"({info.get('repo_path')}) - indexing it here")
            continue
        claims[rel] = name

    for name, info in reg.items():
        if name == project or not info.get("repo_path"):
            continue
        try:
            rp = Path(info["repo_path"]).resolve()
        except Exception:
            continue
        if root not in rp.parents:
            continue
        rel = str(rp.relative_to(root)).replace(os.sep, "/")
        if rel not in claims:
            claims[rel] = name

    for rel, declared_url in submodules(root):
        if rel in claims:
            continue
        sub = root / rel
        sub_url, sub_sha = git_identity(sub) if sub.is_dir() else (None, None)
        url = sub_url or declared_url
        for name, info in reg.items():
            if name == project or info.get("origin_url") != url:
                continue
            their_sha = info.get("head_sha")
            revs = (f"pinned {sub_sha[:7]} vs indexed {their_sha[:7]}"
                    if sub_sha and their_sha else "revisions unknown")
            warnings.append(
                f"{rel}: same repo as project '{name}' ({url}, {revs}). Indexing it here; "
                f"identical chunks dedupe at query time. To skip the subtree entirely and "
                f"accept '{name}' revision, add '# rag:project {rel} = {name}' to .ragignore.")
            break

    return claims, warnings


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
        ".go": "go",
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
    elif name == "go":
        lang = Language(tree_sitter_go.language())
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
    "go": {"function_declaration", "method_declaration"},
    "javascript": {"function_declaration", "method_definition", "generator_function_declaration"},
    "typescript": {"function_declaration", "method_definition", "generator_function_declaration"},
    "tsx": {"function_declaration", "method_definition", "generator_function_declaration"},
    "html": set(),
}
CLASS_TYPES = {
    "python": {"class_definition"},
    # Go names a type on the inner type_spec, not on the type_declaration.
    "go": {"type_spec"},
    "javascript": {"class_declaration"},
    "typescript": {"class_declaration", "interface_declaration", "type_alias_declaration"},
    "tsx": {"class_declaration", "interface_declaration", "type_alias_declaration"},
    "html": set(),
}
# In Python a decorated function shows as decorated_definition wrapping function_definition.
WRAPPER_TYPES = {
    "python": {"decorated_definition"},
    # ponytail: a grouped `type ( A ...; B ... )` yields one chunk named for
    # the first spec. Split per type_spec if grouped blocks start mattering.
    "go": {"type_declaration"},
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

    ignore_spec, explicit_claims = load_ignore_spec(repo_path)
    logging.info(f"Loaded ignore patterns ({len(ignore_spec.patterns)}) from .gitignore/.ragignore/.ignore")

    cfg = load_repo_config(repo_path)
    code_exts = cfg["extensions"]
    code_names = cfg["filenames"]
    skip_dirs = cfg["skip_dirs"]
    max_file_bytes = cfg["max_file_bytes"]
    logging.info(f"Config from {cfg['source']}: exts={' '.join(code_exts)} "
                 f"max_file_bytes={max_file_bytes} extra_skip_dirs={sorted(skip_dirs - SKIP_DIRS) or '-'}")

    claims, claim_warnings = resolve_claims(repo_path, project, explicit_claims, load_registry())
    for w in claim_warnings:
        logging.warning(f"DUPLICATE? {w}")
    # Claimed subtrees are indexed by another project; skip them here and reach
    # them through depends_on instead, so one file is embedded exactly once.
    claimed_dirs = {(repo_path.resolve() / rel) for rel in claims}
    for rel, name in sorted(claims.items()):
        logging.info(f"Skipping {rel}/ - already indexed by project '{name}'")
    depends_on = list(dict.fromkeys(list(depends_on) + sorted(set(claims.values()))))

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
            if dd not in skip_dirs
            and (root_p / dd).resolve() not in claimed_dirs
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
            if not wanted(f, code_exts, code_names):
                continue
            p = Path(root) / f
            if is_ignored(ignore_spec, repo_path, p):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size > max_file_bytes:
                logging.info(f"Skip {p} ({st.st_size} bytes > {max_file_bytes})")
                continue

            file_chunks = chunk_file(p)
            if len(file_chunks) > MAX_CHUNKS_PER_FILE:
                logging.info(f"Cap {p}: {len(file_chunks)} -> {MAX_CHUNKS_PER_FILE} chunks")
                file_chunks = file_chunks[:MAX_CHUNKS_PER_FILE]
            for ch in file_chunks:
                ch["mtime"] = st.st_mtime
                ch["chash"] = chunk_hash(ch["text"])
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
    # origin_url + head_sha are what let a later index prove another checkout of
    # the same repo holds the same code, and skip re-embedding it.
    origin_url, head_sha = git_identity(repo_path)
    reg[project] = {
        "repo_path": str(repo_path.resolve()),
        "depends_on": depends_on,
        "origin_url": origin_url,
        "head_sha": head_sha,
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
        # Identical text is the same answer no matter which checkout it came
        # from; fall back to location for indexes built before chunk hashing.
        key = hit.get(CHASH_KEY) or (hit["path"], hit["line_start"], hit["line_end"])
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
    ap.add_argument("--init-config", type=str, default=None, metavar="REPO_PATH",
                    help="generate REPO_PATH/.ragconfig.toml from what the repo "
                         "actually contains (refuses to overwrite)")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --init-config, print instead of writing")
    ap.add_argument("--claims", type=str, default=None, metavar="REPO_PATH",
                    help="print subtrees of REPO_PATH already indexed by another "
                         "project (for other tools that scan the same tree)")
    args = ap.parse_args()

    if args.init_config:
        root = Path(args.init_config).resolve()
        if not root.is_dir():
            sys.exit(f"not a directory: {root}")
        text = generate_config(root)
        target = root / CONFIG_FILE
        if args.json or args.dry_run:
            print(text, end="")
            if not args.dry_run:
                print(f"# (not written; re-run without --dry-run to create {target})")
            return
        if target.exists():
            sys.exit(f"{target} already exists - delete it or use --dry-run to preview.")
        target.write_text(text)
        print(f"wrote {target}")
        print(text, end="")
        return

    if args.claims:
        root = Path(args.claims).resolve()
        _, explicit = load_ignore_spec(root)
        project = args.project or derive_project_name(root)
        claims, warnings = resolve_claims(root, project, explicit, load_registry())
        if args.json:
            print(json.dumps({"claims": claims, "warnings": warnings}, indent=2))
        else:
            for rel, name in sorted(claims.items()):
                print(f"{rel}\t{name}")
            for w in warnings:
                print(f"# {w}")
        return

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
