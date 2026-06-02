#!/usr/bin/env python3
"""
civic_index.py — build a txtai search index over a civic-mirror tree.

This is a *separate post-download stage* (see CLAUDE.md: PDF->text / search / indexing are
deliberately out of scope for civic_mirror.py and read from the mirror tree so they can be
rebuilt without re-downloading). It:

  1. reads <archive_root>/_state/state.sqlite (READ-ONLY) for the list of stored files,
  2. extracts text from each PDF with PyMuPDF (text-only; scanned/image PDFs yield no text
     and are recorded as "empty" — no OCR),
  3. builds a persistent txtai *hybrid* index (semantic embeddings + BM25 keyword), one
     document per page, enriched with category / event / date / path metadata.

Runs are incremental and resumable by default: files already in the index are skipped, and
the index is saved periodically so a long run survives interruption. Use --rebuild to start
fresh.

Usage:
    python3 civic_index.py --config config.toml                 # full incremental build
    python3 civic_index.py --config config.toml --limit 50      # cautious smoke test
    python3 civic_index.py --config config.toml --rebuild       # discard + rebuild

Extra dependencies (only needed for this stage, NOT for the core mirror):
    pip install txtai pymupdf

NOTE: the first run downloads a sentence-transformer model (~100MB) — needs internet once.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Optional

# Reuse the mirror's config loading + path derivation so both stages agree on locations.
from civic_mirror import load_config, Config

# Embedding model: small, fast, good general-purpose semantic model. Override with --model.
DEFAULT_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

# txtai/PyMuPDF are imported lazily inside functions so the pure helpers below (and
# selftest.py) work without those heavy deps installed.


# --------------------------------------------------------------------------- #
# Pure helpers — name parsing, chunking (network-free, model-free, unit-tested)
# --------------------------------------------------------------------------- #

def doc_key(file_id, sha256_or_10: str) -> str:
    """Stable per-(file, content-version) key. Mirrors the sha256[:10] segment on disk."""
    return f"{file_id}:{str(sha256_or_10)[:10]}"


def parse_event_dir(name: str) -> dict:
    """Parse '<YYYY-MM-DD>__<event-slug>__evt<eventId>' (the event folder name).

    Slugs never contain '__' (slugify collapses to single dashes), so '__' is a safe
    delimiter. Returns best-effort values; missing pieces come back as None/''.
    """
    parts = name.split("__")
    event_date = parts[0] if parts and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[0]) else None
    event_id = None
    if len(parts) >= 2 and parts[-1].startswith("evt"):
        try:
            event_id = int(parts[-1][3:])
        except ValueError:
            event_id = None
    event_slug = "__".join(parts[1:-1]) if len(parts) >= 3 else ""
    return {"event_date": event_date, "event_slug": event_slug, "event_id": event_id}


def parse_file_name(name: str) -> dict:
    """Parse '<type>__f<fileId>__<title-slug>__<sha10>.<ext>' (the stored file name)."""
    stem, ext = os.path.splitext(name)
    ext = ext.lstrip(".").lower()
    parts = stem.split("__")
    file_type = parts[0] if parts else ""
    file_id = None
    if len(parts) >= 2 and parts[1].startswith("f"):
        try:
            file_id = int(parts[1][1:])
        except ValueError:
            file_id = None
    sha10 = parts[-1] if len(parts) >= 3 else ""
    title_slug = "__".join(parts[2:-1]) if len(parts) >= 4 else ""
    return {"file_type": file_type, "file_id": file_id,
            "title_slug": title_slug, "sha10": sha10, "ext": ext}


def title_from_slug(title_slug: str, fallback: str = "") -> str:
    """Human-readable title from a slug: 'sb-12-23-25-packet' -> 'sb 12 23 25 packet'."""
    text = (title_slug or "").replace("-", " ").strip()
    return text or fallback


def chunk_text(text: str, max_chars: int = 2000) -> list[str]:
    """Split text into <=max_chars chunks, preferring whitespace boundaries.

    Empty / whitespace-only input yields []. Used to keep search documents (and snippets)
    bounded and page/section-scoped.
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + max_chars, n)
        if end < n:
            # back up to the last whitespace so we don't split mid-word
            split = text.rfind(" ", start, end)
            if split > start:
                end = split
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        start = max(end, start + 1)
    return chunks


def make_snippet(text: str, terms, width: int = 240, mark=("**", "**")) -> str:
    """A short snippet centered on the first query-term hit, with terms marked.

    `terms` is a query string or list of terms. `mark` wraps each matched term (default
    markdown bold). Whitespace is collapsed. Pure + deterministic for tests.
    """
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return ""
    if isinstance(terms, str):
        words = re.findall(r"\w+", terms)
    else:
        words = [w for t in terms for w in re.findall(r"\w+", str(t))]
    words = [w for w in words if w]

    lower = text.lower()
    pos = -1
    for w in words:
        i = lower.find(w.lower())
        if i != -1 and (pos == -1 or i < pos):
            pos = i
    if pos == -1:
        snippet = text[:width]
        return snippet + ("…" if len(text) > width else "")

    half = width // 2
    start = max(0, pos - half)
    end = min(len(text), start + width)
    snippet = text[start:end]
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    if words:
        pat = re.compile("(" + "|".join(re.escape(w) for w in words) + ")", re.IGNORECASE)
        snippet = pat.sub(lambda m: f"{mark[0]}{m.group(1)}{mark[1]}", snippet)
    return snippet


# --------------------------------------------------------------------------- #
# PDF text extraction (PyMuPDF, lazy import)
# --------------------------------------------------------------------------- #

def _import_pymupdf():
    """Import PyMuPDF by its canonical name `pymupdf`.

    We deliberately avoid `import fitz`: an unrelated PyPI package is *also* named `fitz`
    (it pulls in a `frontend` module) and, if installed, shadows PyMuPDF — every extraction
    then fails with "No module named 'frontend'". `import pymupdf` (PyMuPDF >= 1.24) is the
    collision-free name. We fall back to `fitz` only for very old PyMuPDF installs.
    """
    try:
        import pymupdf
        return pymupdf
    except ImportError:
        import fitz  # legacy PyMuPDF (<1.24); may collide with the bogus `fitz` package
        return fitz


def extract_pages(path: Path) -> list[str]:
    """Return per-page text for a PDF using PyMuPDF. Raises on unreadable files."""
    pymupdf = _import_pymupdf()  # lazy so selftest/help run without it
    pages: list[str] = []
    with pymupdf.open(path) as doc:
        for page in doc:
            pages.append(page.get_text("text"))
    return pages


# --------------------------------------------------------------------------- #
# Mirror DB access (read-only) + metadata enrichment
# --------------------------------------------------------------------------- #

def load_category_names(cfg: Config) -> dict:
    """category_id (str) -> display name, from _state/categories.json (if present)."""
    if not cfg.categories_path.exists():
        return {}
    try:
        catmap = json.loads(cfg.categories_path.read_text())
    except Exception:
        return {}
    return {str(cid): info.get("name", "") for cid, info in catmap.items()}


def read_files(cfg: Config) -> list[sqlite3.Row]:
    """All stored file versions from state.sqlite, opened READ-ONLY."""
    uri = f"file:{cfg.db_path}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT file_id, sha256, category_id, category_slug, event_id, "
            "stored_path, content_type, source_url, first_seen "
            "FROM files ORDER BY first_seen"
        ).fetchall()
    finally:
        con.close()
    return rows


def build_documents(cfg: Config, row: sqlite3.Row, cat_names: dict, max_chars: int):
    """Yield txtai documents (dicts) for one stored file, one per page-chunk.

    Returns (documents, status) where status is 'ok' (>=1 doc), 'empty' (no extractable
    text), or 'missing' (file not on disk). Raises only if extraction itself fails.
    """
    rel = row["stored_path"]
    full = cfg.archive_root / rel
    if not full.exists():
        return [], "missing"

    key = doc_key(row["file_id"], row["sha256"])
    p = Path(rel)
    ev = parse_event_dir(p.parent.name)
    fn = parse_file_name(p.name)
    title = title_from_slug(fn["title_slug"], fallback=fn["file_type"] or p.name)
    cat_name = cat_names.get(str(row["category_id"]), row["category_slug"] or "")

    base = {
        "doc": key,
        "file_id": row["file_id"],
        "sha10": str(row["sha256"])[:10],
        "category_id": row["category_id"],
        "category_slug": row["category_slug"],
        "category_name": cat_name,
        "event_id": row["event_id"] if row["event_id"] is not None else ev["event_id"],
        "event_date": ev["event_date"],
        "file_type": fn["file_type"],
        "title": title,
        "stored_path": rel,
        "source_url": row["source_url"],
    }

    pages = extract_pages(full)
    documents = []
    for pno, page_text in enumerate(pages, start=1):
        for cidx, chunk in enumerate(chunk_text(page_text, max_chars)):
            doc = dict(base)
            doc["id"] = f"{key}:p{pno}:{cidx}"
            doc["page"] = pno
            doc["text"] = chunk
            documents.append(doc)
    return documents, ("ok" if documents else "empty")


# --------------------------------------------------------------------------- #
# Index build
# --------------------------------------------------------------------------- #

def open_index(index_path: Path, model: str, rebuild: bool):
    """Return (embeddings, indexed_keys, initialized).

    Loads an existing index for incremental runs (unless --rebuild); otherwise creates a
    fresh hybrid index. `indexed_keys` is the set of doc keys already present.
    """
    from txtai import Embeddings

    config = {"path": model, "content": True, "hybrid": True}
    embeddings = Embeddings(config)

    indexed_keys: set[str] = set()
    initialized = False
    cfg_file = index_path / "config"
    if not rebuild and (cfg_file.exists() or (index_path / "config.json").exists()):
        embeddings.load(str(index_path))
        initialized = embeddings.count() > 0
        if initialized:
            for r in embeddings.search("select distinct doc from txtai", limit=10_000_000):
                if r.get("doc"):
                    indexed_keys.add(r["doc"])
        print(f"Loaded existing index: {embeddings.count()} chunks, "
              f"{len(indexed_keys)} files already indexed")
    return embeddings, indexed_keys, initialized


def cmd_index(cfg: Config, args) -> int:
    index_path = Path(args.index_path) if args.index_path else (cfg.state_dir / "txtai_index")
    index_path.mkdir(parents=True, exist_ok=True)

    print(f"Archive : {cfg.archive_root}")
    print(f"State DB: {cfg.db_path}")
    print(f"Index   : {index_path}")
    print(f"Model   : {args.model}  (hybrid: semantic + BM25)")

    rows = read_files(cfg)
    print(f"{len(rows)} stored file versions in the mirror.")
    cat_names = load_category_names(cfg)

    embeddings, indexed_keys, initialized = open_index(index_path, args.model, args.rebuild)

    stats = {"seen": 0, "indexed": 0, "skipped": 0, "empty": 0, "missing": 0,
             "failed": 0, "chunks": 0}
    batch: list[dict] = []
    started = time.time()
    last_save = started

    def flush():
        nonlocal initialized, last_save
        if not batch:
            return
        if not initialized:
            embeddings.index(batch)          # first write initializes the index
            initialized = True
        else:
            embeddings.upsert(batch)
        batch.clear()
        # periodic checkpoint so a long run is crash-resumable
        if time.time() - last_save > 120:
            embeddings.save(str(index_path))
            last_save = time.time()

    for row in rows:
        if args.limit and stats["seen"] >= args.limit:
            break
        stats["seen"] += 1
        key = doc_key(row["file_id"], row["sha256"])
        if key in indexed_keys:
            stats["skipped"] += 1
            continue
        try:
            documents, status = build_documents(cfg, row, cat_names, args.max_chars)
        except Exception as exc:  # one bad PDF must never abort the run
            stats["failed"] += 1
            print(f"[FAIL] {row['stored_path']}: {exc}", file=sys.stderr)
            continue

        if status == "missing":
            stats["missing"] += 1
            continue
        if status == "empty":
            stats["empty"] += 1
            indexed_keys.add(key)  # don't reprocess image-only PDFs every run
            continue

        batch.extend(documents)
        stats["chunks"] += len(documents)
        stats["indexed"] += 1
        indexed_keys.add(key)
        if len(batch) >= args.batch_size:
            flush()
        if stats["seen"] % 200 == 0:
            print(f"  …{stats['seen']}/{len(rows)} seen, {stats['indexed']} indexed, "
                  f"{stats['chunks']} chunks")

    flush()
    if initialized:
        embeddings.save(str(index_path))

    elapsed = time.time() - started
    print("\n--- index summary ---")
    print(f"  files seen    : {stats['seen']}")
    print(f"  newly indexed : {stats['indexed']}")
    print(f"  skipped (done): {stats['skipped']}")
    print(f"  empty (no text): {stats['empty']}")
    print(f"  missing on disk: {stats['missing']}")
    print(f"  failed        : {stats['failed']}")
    print(f"  total chunks  : {stats['chunks']}")
    print(f"  elapsed       : {elapsed:.1f}s")
    print(f"  index saved to: {index_path}")
    if not initialized:
        print("  (nothing indexed — no new files with extractable text)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Build a txtai hybrid search index over a civic-mirror tree.")
    p.add_argument("--config", help="Path to config.toml")
    p.add_argument("--portal", help="CivicClerk subdomain (overrides config)")
    p.add_argument("--archive-root", help="Mirror root (overrides config)")
    p.add_argument("--index-path", help="Where to store the index "
                                        "(default <archive_root>/_state/txtai_index)")
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help=f"Sentence-transformer model (default {DEFAULT_MODEL})")
    p.add_argument("--rebuild", action="store_true",
                   help="Discard any existing index and rebuild from scratch")
    p.add_argument("--limit", type=int, default=0,
                   help="Process at most N files (for a cautious first run / testing)")
    p.add_argument("--batch-size", type=int, default=256,
                   help="Documents (chunks) per index batch (default 256)")
    p.add_argument("--max-chars", type=int, default=2000,
                   help="Max characters per indexed chunk (default 2000)")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    overrides = {"portal": args.portal, "archive_root": args.archive_root}
    cfg = load_config(args.config, overrides)
    return cmd_index(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
