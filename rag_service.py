#!/usr/bin/env python3
import os
import time
import argparse
import logging
from datetime import datetime
from pathlib import Path

import numpy as np
import faiss
import ollama
import schedule

# ---------- config ----------
DB_DIR = Path.home() / ".rag_faiss"
REPO_PATH = os.environ.get("RAG_REPO_PATH", str(Path.cwd()))

EMBED_MODEL = os.environ.get("RAG_EMBED_MODEL", "all-minilm")
# keep well under 512 tokens
EMBED_MAX_CHARS = int(os.environ.get("RAG_EMBED_MAX_CHARS", "240"))
CHUNK_SIZE = int(os.environ.get("RAG_CHUNK_SIZE", "240"))
CHUNK_STRIDE = int(os.environ.get("RAG_CHUNK_STRIDE", "240"))

MAX_CHUNKS = int(os.environ.get("RAG_MAX_CHUNKS", "20000"))
CHECKPOINT_EVERY = int(os.environ.get("RAG_CHECKPOINT_EVERY", "500"))

CODE_EXTS = (".py", ".html")

# ---------- logging (Python 3.13 safe) ----------
handler = logging.FileHandler("rag.log")
handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
handler.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO, handlers=[handler])

DB_DIR.mkdir(parents=True, exist_ok=True)


def in_night_window(now: datetime) -> bool:
    # 9PM..midnight OR midnight..6AM
    return (now.hour >= 21) or (now.hour < 6)


def truncate_for_embed(text: str) -> str:
    # embeddings endpoint cares about *tokens*; char truncation is a cheap guardrail
    t = (text or "").strip()
    if len(t) > EMBED_MAX_CHARS:
        t = t[:EMBED_MAX_CHARS]
    return t


def l2_normalize(vec: np.ndarray) -> np.ndarray:
    # cosine similarity via inner product after normalization
    n = np.linalg.norm(vec)
    if n == 0:
        return vec
    return vec / n


def embed_one(text: str) -> np.ndarray:
    t = truncate_for_embed(text)
    if not t:
        return None
    resp = ollama.embeddings(model=EMBED_MODEL, prompt=t)
    v = np.array(resp["embedding"], dtype=np.float32)
    return l2_normalize(v)


def init_index(d: int) -> faiss.Index:
    # HNSW, inner product (cosine via normalization)
    return faiss.IndexHNSWFlat(d, 32, faiss.METRIC_INNER_PRODUCT)


def save_checkpoint(index: faiss.Index, chunks, ids, paths):
    faiss.write_index(index, str(DB_DIR / "index.faiss"))
    np.save(str(DB_DIR / "chunks.npy"), np.array(chunks, dtype=object))
    np.save(str(DB_DIR / "ids.npy"), np.array(ids, dtype=object))
    np.save(str(DB_DIR / "paths.npy"), np.array(paths, dtype=object))


def index_repo(force: bool = False):
    now = datetime.now()
    if not force and not in_night_window(now):
        logging.info("Outside 9PM-6AM window - skipping")
        return

    logging.info(
        f"Indexing started (force={force}) repo={REPO_PATH} model={EMBED_MODEL}")
    chunks, ids, paths = [], [], []
    index = None
    total = 0

    # determine embedding dimension once
    probe = embed_one("probe")
    if probe is None:
        logging.error("Embedding probe failed (empty). Check Ollama + model.")
        return
    d = probe.shape[0]
    index = init_index(d)

    for root, _, files in os.walk(REPO_PATH):
        if (not force) and (not in_night_window(datetime.now())):
            logging.info("Night window ended - stopping")
            break

        for f in files:
            if total >= MAX_CHUNKS:
                logging.info("Max chunks reached - stopping")
                save_checkpoint(index, chunks, ids, paths)
                logging.info("Checkpoint saved (max chunks).")
                return

            if not f.endswith(CODE_EXTS):
                continue

            p = Path(root) / f
            try:
                content = p.read_text(errors="ignore")
            except Exception as e:
                logging.info(f"Skip {p}: {e}")
                continue

            # simple char-based chunking (fast); good enough for code RAG MVP
            for off in range(0, len(content), CHUNK_STRIDE):
                if total >= MAX_CHUNKS:
                    break

                chunk = content[off:off + CHUNK_SIZE]
                if len(chunk.strip()) < 40:
                    continue

                try:
                    v = embed_one(chunk)
                    if v is None:
                        continue
                    index.add(v.reshape(1, -1))
                    chunks.append(chunk)
                    ids.append(f"{p}:{off}")
                    paths.append(str(p))
                    total += 1

                    if total % CHECKPOINT_EVERY == 0:
                        save_checkpoint(index, chunks, ids, paths)
                        logging.info(f"Checkpoint saved: {total} chunks")
                except Exception as e:
                    logging.info(f"Skip {p}: {e}")
                    continue

    # final save
    save_checkpoint(index, chunks, ids, paths)
    logging.info(f"Completed indexing: {total} chunks")


def query(q: str, k: int = 5) -> str:
    try:
        index_path = DB_DIR / "index.faiss"
        if not index_path.exists():
            return "RAG index not ready yet (index.faiss missing). Wait for first checkpoint."

        index = faiss.read_index(str(index_path))
        chunks = np.load(str(DB_DIR / "chunks.npy"), allow_pickle=True)
        ids = np.load(str(DB_DIR / "ids.npy"), allow_pickle=True)

        qv = embed_one(q)
        if qv is None:
            return "Query empty after truncation."

        D, I = index.search(qv.reshape(1, -1), k)
        out = ["\n\n--- RAG CONTEXT ---\n"]
        for i in I[0]:
            out.append(f"{ids[i]}\n{chunks[i]}")
        return "\n\n".join(out)
    except Exception as e:
        return f"RAG query failed: {e}"


def run_daemon():
    schedule.every().day.at("21:00").do(index_repo)  # starts 9PM
    logging.info("RAG daemon running (schedules nightly index at 21:00)")
    while True:
        schedule.run_pending()
        time.sleep(30)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--index", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="Ignore 9PM-6AM window")
    ap.add_argument("--query", type=str)
    ap.add_argument("--k", type=int, default=5)
    args = ap.parse_args()

    if args.index:
        index_repo(force=args.force or True)  # manual index always forces
    elif args.query:
        print(query(args.query, k=args.k))
    else:
        run_daemon()
