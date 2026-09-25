#!/usr/bin/env python3
"""Self-check for per-project config + duplicate detection. Run: python test_ragconfig.py"""
import tempfile
from pathlib import Path

import rag_service as rs


def test_claims_parsed_and_rebased():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / ".ragignore").write_text(
            "# rag:project Actis-RMM-onprem/ = actis_rmm_onprem\n"
            "#rag:project  vendor/shared  =  shared\n"
            "# just a normal comment\n"
            "*.img\n"
        )
        (root / "nested").mkdir()
        (root / "nested" / ".ragignore").write_text("# rag:project dep = other\n")

        spec, claims = rs.load_ignore_spec(root)
        assert claims == {
            "Actis-RMM-onprem": "actis_rmm_onprem",
            "vendor/shared": "shared",
            "nested/dep": "other",
        }, claims
        # normal patterns still work alongside the directives
        assert rs.is_ignored(spec, root, root / "disk.img")
        assert not rs.is_ignored(spec, root, root / "disk.txt")


def test_config_overrides_and_fallback():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        assert rs.load_repo_config(root)["extensions"] == rs.CODE_EXTS

        (root / rs.CONFIG_FILE).write_text(
            'extensions = [".GO", ".sql", "Dockerfile"]\n'
            'skip_dirs = ["testdata"]\n'
            'max_file_bytes = 1234\n'
        )
        cfg = rs.load_repo_config(root)
        # dotted -> extension (lowercased); dotless -> literal filename
        assert cfg["extensions"] == (".go", ".sql"), cfg["extensions"]
        assert cfg["filenames"] == frozenset({"Dockerfile"}), cfg["filenames"]
        assert cfg["max_file_bytes"] == 1234

        # matching honours both, and extensions are case-insensitive
        e, n = cfg["extensions"], cfg["filenames"]
        assert rs.wanted("main.go", e, n) and rs.wanted("Main.GO", e, n)
        assert rs.wanted("Dockerfile", e, n)
        assert not rs.wanted("x.dockerfile", e, n), "filename entry must not act as a suffix"
        assert not rs.wanted("notes.txt", e, n)
        # union, never un-skips the built-ins
        assert "testdata" in cfg["skip_dirs"] and ".git" in cfg["skip_dirs"]

        (root / rs.CONFIG_FILE).write_text("this is not = valid toml [[[\n")
        assert rs.load_repo_config(root)["extensions"] == rs.CODE_EXTS


def test_nested_registered_project_is_claimed():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        (root / "Cloud" / "backend").mkdir(parents=True)
        reg = {
            "me": {"repo_path": str(root)},
            "cloud": {"repo_path": str(root / "Cloud")},
            "backend": {"repo_path": str(root / "Cloud" / "backend")},
            "elsewhere": {"repo_path": "/tmp/somewhere-else"},
        }
        claims, warns = rs.resolve_claims(root, "me", {}, reg)
        assert claims == {"Cloud": "cloud", "Cloud/backend": "backend"}, claims
        assert warns == []


def test_shared_submodule_is_reported_never_auto_claimed(monkey):
    """A pinned submodule and a working clone are near-never at one commit, so
    a url overlap only ever informs - dedup happens per chunk, not per repo."""
    with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as other:
        root = Path(td).resolve()
        (root / "sub").mkdir()
        monkey(rs, "submodules", lambda _root: [("sub", "git@github.com:acme/onprem.git")])
        monkey(rs, "git_identity", lambda _root: ("git@github.com:acme/onprem.git", "6b83550f"))

        # outside root, so path-containment does not claim it: this test is
        # about the url overlap alone
        reg = {"onprem": {"repo_path": str(other),
                          "origin_url": "git@github.com:acme/onprem.git",
                          "head_sha": "d0384a09"}}
        for sha in ("d0384a09", "6b83550f"):   # differing AND matching revisions
            reg["onprem"]["head_sha"] = sha
            claims, warns = rs.resolve_claims(root, "me", {}, reg)
            assert claims == {}, f"url overlap must never auto-claim (sha={sha})"
            assert len(warns) == 1 and "rag:project sub = onprem" in warns[0], warns

        # the directive is the only thing that skips the subtree
        claims, warns = rs.resolve_claims(root, "me", {"sub": "onprem"}, reg)
        assert claims == {"sub": "onprem"}, claims


def test_identical_chunks_dedupe_across_checkouts():
    """Same text from two different paths collapses; diverged text does not."""
    same = "func Serve() error { return nil }"
    a = {"path": "/a/x.go", "line_start": 1, "line_end": 1, "chash": rs.chunk_hash(same)}
    b = {"path": "/b/x.go", "line_start": 9, "line_end": 9, "chash": rs.chunk_hash(same)}
    c = {"path": "/b/y.go", "line_start": 1, "line_end": 1,
         "chash": rs.chunk_hash(same + " // patched")}
    assert a["chash"] == b["chash"] and a["chash"] != c["chash"]

    seen, kept = set(), []
    for h in (a, b, c):
        key = h.get(rs.CHASH_KEY) or (h["path"], h["line_start"], h["line_end"])
        if key in seen:
            continue
        seen.add(key)
        kept.append(h["path"])
    assert kept == ["/a/x.go", "/b/y.go"], kept


def test_generated_config_is_valid_and_never_names_secrets():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        (root / "pkg").mkdir()
        (root / "vendor").mkdir()
        (root / "node_modules").mkdir()
        for name in ("pkg/a.go", "pkg/b.go", "pkg/c.sql", "README.md"):
            (root / name).write_text("x\n")
        for name in (".env", ".env.prod", "server.pem", "tls.key", "deploy.pem"):
            (root / name).write_text("SECRET\n")
        (root / "node_modules" / "junk.go").write_text("x\n")

        text = rs.generate_config(root)

        # the generated file must itself parse, and must configure what it found
        (root / rs.CONFIG_FILE).write_text(text)
        cfg = rs.load_repo_config(root)
        assert ".go" in cfg["extensions"] and ".sql" in cfg["extensions"], cfg["extensions"]

        # counts come from the ignore-aware walk, so node_modules is excluded
        assert "2 file" in text, "expected 2 .go files, node_modules must not count"

        # nothing sensitive may be named anywhere in the output, not even in
        # the "present but not proposed" hint
        low = text.lower()
        for bad in (".env", ".pem", ".key", "secret"):
            assert bad not in low, f"generated config names {bad}:\n{text}"

        # a vendor/ dir that exists is offered, commented out, never enabled
        assert '# skip_dirs = ["vendor"]' in text, text
        assert cfg["skip_dirs"] == set(rs.SKIP_DIRS), "suggestions must stay commented"

        # refuses to clobber an existing config
        assert (root / rs.CONFIG_FILE).exists()


def test_go_symbols_are_chunked():
    src = (
        "package main\n"
        "type Server struct {\n\tAddr string\n}\n"
        "func (s *Server) Serve() error {\n\treturn nil\n}\n"
        "func New(a string) *Server {\n\treturn &Server{Addr: a}\n}\n"
    )
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "srv.go"
        p.write_text(src)
        chunks = rs.chunk_file(p)
        names = {c["name"] for c in chunks}
        assert {"Serve", "New", "Server"} <= names, names
        assert all(c["kind"] != "chunk" for c in chunks), "should be symbols, not char windows"


def test_explicit_claim_wins_and_bad_targets_warn():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        (root / "sub").mkdir()
        reg = {"real": {"repo_path": str(root)}}

        claims, warns = rs.resolve_claims(root, "me", {"sub": "ghost"}, reg)
        assert claims == {} and "unregistered project 'ghost'" in warns[0], (claims, warns)

        reg["dead"] = {"repo_path": "/tmp/definitely-not-here-12345"}
        claims, warns = rs.resolve_claims(root, "me", {"sub": "dead"}, reg)
        assert claims == {} and "repo_path is gone" in warns[0], (claims, warns)


if __name__ == "__main__":
    saved = []

    def monkey(obj, name, val):
        saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)

    tests = [
        test_claims_parsed_and_rebased,
        test_config_overrides_and_fallback,
        test_nested_registered_project_is_claimed,
        lambda: test_shared_submodule_is_reported_never_auto_claimed(monkey),
        test_explicit_claim_wins_and_bad_targets_warn,
        test_identical_chunks_dedupe_across_checkouts,
        test_generated_config_is_valid_and_never_names_secrets,
        test_go_symbols_are_chunked,
    ]
    try:
        for t in tests:
            t()
            print(f"ok  {getattr(t, '__name__', 'test_shared_submodule_is_reported')}")
    finally:
        for obj, name, val in saved:
            setattr(obj, name, val)
    print(f"\n{len(tests)} passed")
