#!/usr/bin/env python3
"""
civic_search.py — search the txtai index built by civic_index.py.

Loads the hybrid (semantic + BM25) index and returns ranked *documents* for a query,
enriched with category / event / date / path metadata. Page-level hits are collapsed back
to one result per document (best score + best-matching snippet).

Usage:
    python3 civic_search.py --config config.toml "select board budget"
    python3 civic_search.py --config config.toml -n 20 "snow removal contract"
    python3 civic_search.py --config config.toml --category select-board-26 "warrant article"
    python3 civic_search.py --config config.toml --since 2024-01-01 --json "zoning"

Extra dependencies (only for the index/search stage): pip install txtai pymupdf
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from civic_mirror import load_config, Config
from civic_index import make_snippet


def open_index(index_path: Path):
    from txtai import Embeddings
    if not (index_path / "config").exists() and not (index_path / "config.json").exists():
        raise SystemExit(
            f"No index found at {index_path}. Build one first:\n"
            f"  python3 civic_index.py --config <config.toml>")
    embeddings = Embeddings()
    embeddings.load(str(index_path))
    return embeddings


def search(embeddings, query: str, limit: int, category=None, since=None, until=None):
    """Run a hybrid search and collapse page-hits into ranked documents.

    We over-fetch chunk hits (limit * 8) so grouping by `doc` still yields ~limit docs.
    """
    where = ["similar(:q)"]
    params = {"q": query}
    if category:
        where.append("category_slug = :cat")
        params["cat"] = category
    if since:
        where.append("event_date >= :since")
        params["since"] = since
    if until:
        where.append("event_date <= :until")
        params["until"] = until

    fetch = max(limit * 8, 40)
    sql = (
        "select doc, file_id, title, file_type, category_slug, category_name, "
        "event_id, event_date, page, stored_path, source_url, text, score "
        "from txtai where " + " and ".join(where) + f" limit {fetch}"
    )
    rows = embeddings.search(sql, parameters=params)

    best: dict = {}
    for r in rows:
        key = r.get("doc")
        if key is None:
            continue
        cur = best.get(key)
        if cur is None or (r.get("score") or 0) > (cur.get("score") or 0):
            best[key] = r
    results = sorted(best.values(), key=lambda r: r.get("score") or 0, reverse=True)
    return results[:limit]


def print_human(cfg: Config, results: list, query: str) -> None:
    if not results:
        print("No results.")
        return
    for i, r in enumerate(results, start=1):
        score = r.get("score") or 0.0
        title = r.get("title") or "(untitled)"
        cat = r.get("category_name") or r.get("category_slug") or "?"
        date = r.get("event_date") or "????-??-??"
        page = r.get("page")
        rel = r.get("stored_path") or ""
        full = (cfg.archive_root / rel) if rel else ""
        snippet = make_snippet(r.get("text") or "", query, width=240)

        print(f"\n[{i}] {title}   (score {score:.3f})")
        print(f"    {cat}  ·  {date}  ·  {r.get('file_type') or 'file'}  ·  page {page}")
        print(f"    {full}")
        if snippet:
            print(f"    {snippet}")


def print_json(cfg: Config, results: list, query: str) -> None:
    out = []
    for r in results:
        rel = r.get("stored_path") or ""
        out.append({
            "score": r.get("score"),
            "title": r.get("title"),
            "file_type": r.get("file_type"),
            "category_slug": r.get("category_slug"),
            "category_name": r.get("category_name"),
            "event_id": r.get("event_id"),
            "event_date": r.get("event_date"),
            "page": r.get("page"),
            "file_id": r.get("file_id"),
            "stored_path": rel,
            "full_path": str(cfg.archive_root / rel) if rel else None,
            "source_url": r.get("source_url"),
            "snippet": make_snippet(r.get("text") or "", query, width=240, mark=("", "")),
        })
    print(json.dumps({"query": query, "results": out}, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Search the civic-mirror txtai index (hybrid: semantic + keyword).")
    p.add_argument("query", help="Search query / term(s)")
    p.add_argument("--config", help="Path to config.toml")
    p.add_argument("--portal", help="CivicClerk subdomain (overrides config)")
    p.add_argument("--archive-root", help="Mirror root (overrides config)")
    p.add_argument("--index-path", help="Index location "
                                        "(default <archive_root>/_state/txtai_index)")
    p.add_argument("-n", "--limit", type=int, default=10, help="Max results (default 10)")
    p.add_argument("--category", help="Filter by category slug (see list-categories)")
    p.add_argument("--since", help="Only events on/after this date (YYYY-MM-DD)")
    p.add_argument("--until", help="Only events on/before this date (YYYY-MM-DD)")
    p.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    overrides = {"portal": args.portal, "archive_root": args.archive_root}
    cfg = load_config(args.config, overrides)
    index_path = Path(args.index_path) if args.index_path else (cfg.state_dir / "txtai_index")

    embeddings = open_index(index_path)
    results = search(embeddings, args.query, args.limit,
                     category=args.category, since=args.since, until=args.until)
    if args.json:
        print_json(cfg, results, args.query)
    else:
        print_human(cfg, results, args.query)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
