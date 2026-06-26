#!/usr/bin/env python3
"""MCP server exposing the multi-project FAISS+BM25 code-RAG index as Claude tools.

Talks to the long-running rag_service.py daemon over a Unix socket.
"""
import json
import os
import socket
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("rag-service")

SOCKET_PATH = Path(os.environ.get(
    "RAG_SOCKET", str(Path.home() / ".rag_faiss" / "query.sock")
))


def _send(cmd: str, args: dict, timeout: float = 120.0) -> dict:
    """Send a JSON-RPC request to the rag_service socket and return the response."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(SOCKET_PATH))
    except (FileNotFoundError, ConnectionRefusedError) as e:
        return {"ok": False, "error": (
            f"rag_service not reachable at {SOCKET_PATH}: {e}. "
            f"Start it with: python {Path(__file__).with_name('rag_service.py')}"
        )}
    try:
        s.sendall(
            (json.dumps({"cmd": cmd, "args": args}) + "\n").encode("utf-8"))
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        if not buf:
            return {"ok": False, "error": "empty response from rag_service"}
        return json.loads(buf.decode("utf-8").splitlines()[-1])
    except socket.timeout:
        return {"ok": False, "error": f"rag_service timed out after {timeout}s"}
    except Exception as e:
        return {"ok": False, "error": f"socket error: {e}"}
    finally:
        s.close()


def _err(resp: dict) -> str | None:
    if not resp.get("ok"):
        return f"ERROR: {resp.get('error', 'unknown')}"
    return None


@mcp.tool()
def rag_query(question: str, k: int = 5, project: str | None = None,
              cwd: str | None = None) -> str:
    """Hybrid (FAISS + BM25) search over the indexed code.

    Returns up to *k* code chunks with file:line ranges and scores, merged
    across the active project and its declared dependencies.

    - *project*: explicit project id. If omitted, resolved from *cwd*.
    - *cwd*: working directory whose enclosing repo decides the project.
      Pass your current project root when calling from an editor or shell.
    """
    resp = _send("query", {"question": question, "k": k,
                           "project": project, "cwd": cwd}, timeout=60)
    if (e := _err(resp)):
        return e
    hits = resp["data"]
    if hits and isinstance(hits, list) and isinstance(hits[0], dict) and "error" in hits[0]:
        return f"ERROR: {hits[0]['error']}"
    if not hits:
        return "(no results)"
    parts = []
    for i, h in enumerate(hits, 1):
        head = f"[{i}] {h.get('project', '?')} :: {h['path']}:{h['line_start']}-{h['line_end']}"
        if h.get("name"):
            head += f"  {h['name']} ({h.get('kind', '')})"
        head += (f"  rrf={h.get('rrf', 0):.4f}"
                 f" vec={h.get('vec_score', 0):.3f}"
                 f" bm25={h.get('bm25_score', 0):.2f}")
        if h.get("stale"):
            head += f"  ⚠STALE({h.get('stale_reason', '?')})"
        parts.append(head + "\n" + h["text"])
    return "\n\n".join(parts)


@mcp.tool()
def rag_index(repo_path: str, project: str | None = None,
              depends_on: list[str] | str | None = None,
              include_deps: bool = False) -> str:
    """Trigger an on-demand reindex of *repo_path* into project *project*.

    Runs in a background thread inside the rag_service daemon; returns
    immediately. Pass *depends_on* (list or comma-separated string) of
    project ids to merge their results into queries from this project.

    Set *include_deps=true* to also reindex this project's transitive
    dependency closure (each dep from its own registered repo_path), so the
    whole graph this project reads from is refreshed in one job.

    Progress lands in rag.log; status via rag_index_status.
    """
    resp = _send("index", {"repo_path": repo_path, "project": project,
                           "depends_on": depends_on,
                           "include_deps": include_deps}, timeout=10)
    if (e := _err(resp)):
        return e
    return resp["data"]


@mcp.tool()
def rag_index_status() -> str:
    """Return whether a background index job is currently running."""
    resp = _send("index_status", {}, timeout=5)
    if (e := _err(resp)):
        return e
    return resp["data"]


@mcp.tool()
def rag_list_projects() -> str:
    """List every registered project: id, repo_path, deps, embed model, chunk count."""
    resp = _send("list_projects", {}, timeout=5)
    if (e := _err(resp)):
        return e
    return resp["data"] or "(no projects)"


@mcp.tool()
def rag_delete_project(project: str, confirm: bool = False) -> str:
    """Delete a project: drop its index files and unregister it.

    Destructive and irreversible. Also strips *project* from the
    *depends_on* of any project that referenced it. You must pass
    *confirm=true* to actually delete; otherwise this is a no-op.
    """
    if not confirm:
        return "please reinvoke with confirm=true"
    resp = _send("delete_project", {"project": project}, timeout=10)
    if (e := _err(resp)):
        return e
    return resp["data"]


@mcp.tool()
def rag_symbol(name: str, project: str | None = None,
               cwd: str | None = None) -> str:
    """Look up a function/class/method by name (case-insensitive substring).

    Returns matches across the active project + its deps. Use this whenever
    you already know the identifier you're after — it's more precise than
    vector search for known names.
    """
    resp = _send(
        "symbol", {"name": name, "project": project, "cwd": cwd}, timeout=10)
    if (e := _err(resp)):
        return e
    hits = resp["data"]
    if not hits:
        return "(no matches)"
    return "\n".join(
        f"{h['project']}  {h['full']}  {h['path']}:{h['line_start']}-{h['line_end']} ({h['kind']})"
        for h in hits
    )


@mcp.tool()
def rag_expand(path: str, line: int) -> str:
    """Return the full enclosing function/class for *path*:*line*.

    Use after a rag_query hit when you need the whole symbol body instead
    of just the matched chunk.
    """
    resp = _send("expand", {"path": path, "line": line}, timeout=10)
    if (e := _err(resp)):
        return e
    sym = resp["data"]
    if not sym:
        return "(no enclosing symbol)"
    head = f"{sym.get('name', '')} ({sym.get('kind', '')})  {sym['path']}:{sym['line_start']}-{sym['line_end']}"
    return head + "\n" + sym["text"]


if __name__ == "__main__":
    mcp.run()
