#!/usr/bin/env python3
"""graphkit — canned graphify pipeline.

Replaces the long inline `python -c "..."` blocks the graphify skill emits on
every run. Each pipeline step is a subcommand here, so a skill calls it by path
(`<graphify_python> ~/RAG_SERVICE/graphkit.py build .`) instead of re-emitting
~200 lines of orchestration code per run — that is the token saving.

MUST run under the interpreter that has `graphify` importable (the pipx venv),
not the rag-service venv. Resolve it from `graphify-out/.graphify_python`.

All state files live under <out>/ (default ./graphify-out), exactly the temp
layout the graphify skill uses, so the two are interchangeable mid-pipeline.

Subcommands:
  detect   PATH                      scan corpus -> .graphify_detect.json (+ counts)
  ast      PATH                      AST extract code -> .graphify_ast.json
  semcache PATH                      check semantic cache -> .graphify_cached.json/.graphify_uncached.txt
  semmerge PATH                      merge .graphify_chunk_*.json + cache -> .graphify_semantic.json
  semgemini PATH                     semantic extract uncached via Gemini (needs openai + key)
  semnone  PATH                      write empty semantic (code-only corpus)
  extract  PATH                      merge AST + semantic -> .graphify_extract.json
  build    PATH [--directed]         build/cluster/analyze -> graph.json, GRAPH_REPORT.md, .graphify_analysis.json
  health   PATH [--directed]         read-only integrity diagnostic
  relabel  PATH --labels-file F [--directed]   regen report with community labels
  finish   PATH                      save manifest, update cost.json, delete temps
  autobuild PATH [--directed] [--backend none|gemini]
                                     detect->ast->semantic->extract->build->health (stops before finish)
"""
import argparse
import glob
import json
import subprocess
import sys
from pathlib import Path


def _out(args) -> Path:
    d = Path(args.out)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(p: Path, default=None):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def _write(p: Path, obj):
    p.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def rag_claims(path: Path) -> dict[str, str]:
    """Subtrees of *path* that another rag project already indexes.

    Shells out to rag_service's own CLI rather than importing it: graphkit runs
    under the graphify interpreter, which has none of rag-service's deps (faiss,
    ollama, pathspec). Fails soft - no rag venv, no daemon, no registry all just
    mean "no claims", and the graph is built over the whole tree as before.
    """
    py = Path(__file__).with_name(".venv") / "bin" / "python"
    if not py.exists():
        return {}
    try:
        r = subprocess.run([str(py), str(Path(__file__).with_name("rag_service.py")),
                            "--claims", str(path), "--json"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            return {}
        return json.loads(r.stdout).get("claims", {})
    except Exception:
        return {}


# ---------------------------------------------------------------- detect
def cmd_detect(args):
    from graphify.detect import detect
    out = _out(args)
    # Skip subtrees another rag project already owns, so a submodule is not
    # graphed here AND indexed there. extra_excludes is gitignore syntax
    # anchored at the scan root and applied last, so it wins over
    # .graphifyignore/.gitignore.
    claims = {} if args.no_rag_excludes else rag_claims(Path(args.path).resolve())
    for rel, name in sorted(claims.items()):
        print(f"excluding {rel}/ (rag project '{name}' indexes it)")
    result = detect(Path(args.path),
                    extra_excludes=[rel.rstrip("/") + "/" for rel in claims] or None)
    _write(out / ".graphify_detect.json", result)
    files = result.get("files", {})
    print(f"total_files {result.get('total_files', 0)}")
    print(f"total_words {result.get('total_words', 0)}")
    print(f"skipped_sensitive {len(result.get('skipped_sensitive', []) or [])}")
    for cat in ("code", "document", "paper", "image", "video"):
        print(f"{cat} {len(files.get(cat, []) or [])}")


# ---------------------------------------------------------------- ast
def cmd_ast(args):
    from graphify.extract import collect_files, extract
    out = _out(args)
    detect = _read(out / ".graphify_detect.json", {})
    code_files = []
    for f in detect.get("files", {}).get("code", []):
        p = Path(f)
        code_files.extend(collect_files(p) if p.is_dir() else [p])
    if code_files:
        result = extract(code_files, cache_root=Path(args.path))
        _write(out / ".graphify_ast.json", result)
        print(f"AST: {len(result['nodes'])} nodes, {len(result['edges'])} edges")
    else:
        _write(out / ".graphify_ast.json",
               {"nodes": [], "edges": [], "input_tokens": 0, "output_tokens": 0})
        print("No code files - skipping AST extraction")


# ---------------------------------------------------------------- semantic cache
def cmd_semcache(args):
    from graphify.cache import check_semantic_cache
    out = _out(args)
    detect = _read(out / ".graphify_detect.json", {})
    all_files = [f for cat in ("document", "paper", "image")
                 for f in detect.get("files", {}).get(cat, [])]
    cn, ce, ch, uncached = check_semantic_cache(all_files, root=args.path)
    if cn or ce or ch:
        _write(out / ".graphify_cached.json", {"nodes": cn, "edges": ce, "hyperedges": ch})
    else:
        (out / ".graphify_cached.json").unlink(missing_ok=True)
    (out / ".graphify_uncached.txt").write_text("\n".join(uncached), encoding="utf-8")
    print(f"Cache: {len(all_files) - len(uncached)} files hit, {len(uncached)} need extraction")


# ---------------------------------------------------------------- semantic merge (from chunks)
def cmd_semmerge(args):
    from graphify.cache import save_semantic_cache
    out = _out(args)
    chunks = sorted(glob.glob(str(out / ".graphify_chunk_*.json")))
    nodes, edges, hyper, tin, tout = [], [], [], 0, 0
    for c in chunks:
        d = _read(Path(c), {})
        nodes += d.get("nodes", [])
        edges += d.get("edges", [])
        hyper += d.get("hyperedges", [])
        tin += d.get("input_tokens", 0)
        tout += d.get("output_tokens", 0)
    new = {"nodes": nodes, "edges": edges, "hyperedges": hyper,
           "input_tokens": tin, "output_tokens": tout}
    saved = save_semantic_cache(nodes, edges, hyper, root=args.path)

    cached = _read(out / ".graphify_cached.json",
                   {"nodes": [], "edges": [], "hyperedges": []})
    all_nodes = cached["nodes"] + new["nodes"]
    seen, deduped = set(), []
    for n in all_nodes:
        if n["id"] not in seen:
            seen.add(n["id"])
            deduped.append(n)
    merged = {
        "nodes": deduped,
        "edges": cached["edges"] + new["edges"],
        "hyperedges": cached.get("hyperedges", []) + new["hyperedges"],
        "input_tokens": tin,
        "output_tokens": tout,
    }
    _write(out / ".graphify_semantic.json", merged)
    for f in (".graphify_cached.json", ".graphify_uncached.txt"):
        (out / f).unlink(missing_ok=True)
    print(f"Semantic: {len(deduped)} nodes, {len(merged['edges'])} edges "
          f"({len(chunks)} chunks, {saved} cached)")


# ---------------------------------------------------------------- semantic via gemini
def cmd_semgemini(args):
    from graphify.llm import extract_corpus_parallel
    out = _out(args)
    uncached = [l for l in (out / ".graphify_uncached.txt").read_text(
        encoding="utf-8").splitlines() if l.strip()] if (out / ".graphify_uncached.txt").exists() else []
    if not uncached:
        _write(out / ".graphify_chunk_gemini.json",
               {"nodes": [], "edges": [], "hyperedges": [], "input_tokens": 0, "output_tokens": 0})
        print("nothing to extract")
        return
    res = extract_corpus_parallel(uncached, backend="gemini")
    _write(out / ".graphify_chunk_gemini.json", {
        "nodes": res.get("nodes", []),
        "edges": res.get("edges", []),
        "hyperedges": res.get("hyperedges", []),
        "input_tokens": res.get("input_tokens", 0),
        "output_tokens": res.get("output_tokens", 0),
    })
    print(f"Gemini: {len(res.get('nodes', []))} nodes, {len(res.get('edges', []))} edges, "
          f"{res.get('input_tokens', 0):,} in / {res.get('output_tokens', 0):,} out")


# ---------------------------------------------------------------- semantic empty
def cmd_semnone(args):
    out = _out(args)
    _write(out / ".graphify_semantic.json",
           {"nodes": [], "edges": [], "hyperedges": [], "input_tokens": 0, "output_tokens": 0})
    print("semantic: empty (code-only)")


# ---------------------------------------------------------------- extract merge
def cmd_extract(args):
    out = _out(args)
    ast = _read(out / ".graphify_ast.json", {"nodes": [], "edges": []})
    sem = _read(out / ".graphify_semantic.json", {"nodes": [], "edges": []})
    seen = {n["id"] for n in ast["nodes"]}
    merged_nodes = list(ast["nodes"])
    for n in sem["nodes"]:
        if n["id"] not in seen:
            merged_nodes.append(n)
            seen.add(n["id"])
    merged = {
        "nodes": merged_nodes,
        "edges": ast["edges"] + sem["edges"],
        "hyperedges": sem.get("hyperedges", []),
        "input_tokens": sem.get("input_tokens", 0),
        "output_tokens": sem.get("output_tokens", 0),
    }
    _write(out / ".graphify_extract.json", merged)
    print(f"Merged: {len(merged_nodes)} nodes, {len(merged['edges'])} edges "
          f"({len(ast['nodes'])} AST + {len(sem['nodes'])} semantic)")


# ---------------------------------------------------------------- build
def cmd_build(args):
    from graphify.build import build_from_json
    from graphify.cluster import cluster, score_all
    from graphify.analyze import god_nodes, surprising_connections, suggest_questions
    from graphify.report import generate
    from graphify.export import to_json
    out = _out(args)
    extraction = _read(out / ".graphify_extract.json")
    detection = _read(out / ".graphify_detect.json")
    if extraction is None or detection is None:
        sys.exit("ERROR: run detect/ast/extract before build.")
    G = build_from_json(extraction, root=args.path, directed=args.directed)
    if G.number_of_nodes() == 0:
        sys.exit("ERROR: Graph is empty - extraction produced no nodes.")
    communities = cluster(G)
    cohesion = score_all(G, communities)
    tokens = {"input": extraction.get("input_tokens", 0),
              "output": extraction.get("output_tokens", 0)}
    gods = god_nodes(G)
    surprises = surprising_connections(G, communities)
    labels = {cid: "Community " + str(cid) for cid in communities}
    questions = suggest_questions(G, communities, labels)
    if not to_json(G, communities, str(out / "graph.json")):
        sys.exit("ERROR: refused to shrink graph.json (#479). Re-run full build if intentional.")
    report = generate(G, communities, cohesion, labels, gods, surprises,
                      detection, tokens, args.path, suggested_questions=questions)
    (out / "GRAPH_REPORT.md").write_text(report, encoding="utf-8")
    _write(out / ".graphify_analysis.json", {
        "communities": {str(k): v for k, v in communities.items()},
        "cohesion": {str(k): v for k, v in cohesion.items()},
        "gods": gods, "surprises": surprises, "questions": questions,
    })
    print(f"Graph: {G.number_of_nodes()} nodes, {G.number_of_edges()} edges, "
          f"{len(communities)} communities")


# ---------------------------------------------------------------- health
def cmd_health(args):
    from graphify.diagnostics import diagnose_extraction, format_diagnostic_report
    out = _out(args)
    extraction = _read(out / ".graphify_extract.json")
    if extraction is None:
        sys.exit("ERROR: run extract before health.")
    summary = diagnose_extraction(extraction, directed=args.directed, root=args.path)
    print(format_diagnostic_report(summary))
    flags = [f"{summary[k]} {label}" for k, label in (
        ("dangling_endpoint_edges", "dangling-endpoint edges"),
        ("missing_endpoint_edges", "missing-endpoint edges"),
        ("self_loop_edges", "self-loop edges"),
        ("directed_same_endpoint_collapsed_edges", "collapsed (directed) edges"),
        ("undirected_same_endpoint_collapsed_edges", "collapsed (undirected) edges"),
    ) if summary.get(k, 0)]
    print("GRAPH HEALTH WARNING: " + "; ".join(flags) +
          " - graph may be incomplete/corrupt." if flags
          else "Graph health: OK (no dangling/missing/collapsed edges).")


# ---------------------------------------------------------------- relabel
def cmd_relabel(args):
    from graphify.build import build_from_json
    from graphify.analyze import suggest_questions
    from graphify.report import generate
    out = _out(args)
    extraction = _read(out / ".graphify_extract.json")
    detection = _read(out / ".graphify_detect.json")
    analysis = _read(out / ".graphify_analysis.json")
    if not (extraction and detection and analysis):
        sys.exit("ERROR: run build before relabel (need extract/detect/analysis).")
    raw = json.loads(Path(args.labels_file).read_text(encoding="utf-8"))
    labels = {int(k): v for k, v in raw.items()}
    G = build_from_json(extraction, root=args.path, directed=args.directed)
    communities = {int(k): v for k, v in analysis["communities"].items()}
    cohesion = {int(k): v for k, v in analysis["cohesion"].items()}
    tokens = {"input": extraction.get("input_tokens", 0),
              "output": extraction.get("output_tokens", 0)}
    questions = suggest_questions(G, communities, labels)
    report = generate(G, communities, cohesion, labels, analysis["gods"],
                      analysis["surprises"], detection, tokens, args.path,
                      suggested_questions=questions)
    (out / "GRAPH_REPORT.md").write_text(report, encoding="utf-8")
    _write(out / ".graphify_labels.json", {str(k): v for k, v in labels.items()})
    print("Report updated with community labels")


# ---------------------------------------------------------------- finish
def cmd_finish(args):
    from datetime import datetime, timezone
    from graphify.detect import save_manifest
    out = _out(args)
    detect = _read(out / ".graphify_detect.json", {})
    save_manifest(detect.get("all_files") or detect.get("files", {}), root=args.path)
    extract = _read(out / ".graphify_extract.json", {})
    itok, otok = extract.get("input_tokens", 0), extract.get("output_tokens", 0)
    cost = _read(out / "cost.json",
                 {"runs": [], "total_input_tokens": 0, "total_output_tokens": 0})
    cost["runs"].append({"date": datetime.now(timezone.utc).isoformat(),
                         "input_tokens": itok, "output_tokens": otok,
                         "files": detect.get("total_files", 0)})
    cost["total_input_tokens"] += itok
    cost["total_output_tokens"] += otok
    _write(out / "cost.json", cost)
    for f in (".graphify_detect.json", ".graphify_extract.json", ".graphify_ast.json",
              ".graphify_semantic.json", ".graphify_analysis.json", ".needs_update"):
        (out / f).unlink(missing_ok=True)
    for c in glob.glob(str(out / ".graphify_chunk_*.json")):
        Path(c).unlink(missing_ok=True)
    print(f"This run: {itok:,} input, {otok:,} output tokens")
    print(f"All time: {cost['total_input_tokens']:,} input, "
          f"{cost['total_output_tokens']:,} output ({len(cost['runs'])} runs)")


# ---------------------------------------------------------------- autobuild
def cmd_autobuild(args):
    cmd_detect(args)
    cmd_ast(args)
    if args.backend == "gemini":
        cmd_semcache(args)
        cmd_semgemini(args)
        cmd_semmerge(args)
    else:
        cmd_semnone(args)
    cmd_extract(args)
    cmd_build(args)
    cmd_health(args)
    print("autobuild done (placeholder labels). Run relabel then finish.")


def main():
    ap = argparse.ArgumentParser(prog="graphkit")
    ap.add_argument("--out", default="graphify-out", help="state/output dir (default: ./graphify-out)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("detect", "ast", "semcache", "semmerge", "semgemini",
                 "semnone", "extract", "build", "health", "relabel",
                 "finish", "autobuild"):
        p = sub.add_parser(name)
        p.add_argument("path")
        if name in ("detect", "autobuild"):
            p.add_argument("--no-rag-excludes", action="store_true",
                           help="graph subtrees even if another rag project indexes them")
        if name in ("build", "health", "relabel", "autobuild"):
            p.add_argument("--directed", action="store_true")
        if name == "relabel":
            p.add_argument("--labels-file", required=True)
        if name == "autobuild":
            p.add_argument("--backend", choices=["none", "gemini"], default="none")
    args = ap.parse_args()
    globals()[f"cmd_{args.cmd}"](args)


if __name__ == "__main__":
    main()
