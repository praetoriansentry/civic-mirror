# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`civic-mirror` downloads and stores every public file from a **CivicClerk** municipal portal
(e.g. `brooklinema.api.civicclerk.com`) into a plain directory tree servable as a static HTTP
listing. It is **download + store only** — PDF→text, search, and indexing are explicitly out of
scope and meant to run as separate stages reading from the mirror tree (so they can be rebuilt
without re-downloading). Keep that scope boundary in mind before adding features.

Nearly all logic lives in one file: `civic_mirror.py` (~840 lines, stdlib + `requests` only).

Full-text **search/indexing is a separate post-download stage** (the scope boundary above):
`civic_index.py` extracts text (PyMuPDF, text-only — no OCR) and builds a txtai **hybrid**
index (semantic + BM25) at `<archive_root>/_state/txtai_index/`; `civic_search.py` queries it.
Both reuse `civic_mirror.load_config`, read `state.sqlite` **read-only**, and depend on
`txtai`+`pymupdf` (the core mirror stays stdlib+requests). Indexing is incremental/resumable
and follows the same "one bad file never aborts the run" convention. See `requirements.txt`.

## Commands

```bash
# Setup
cp config.example.toml config.toml          # then set `portal` and `archive_root`
pip install requests                          # only third-party dep; needs Python 3.11+ (tomllib)

# Run the offline test suite (no network) — do this after any change
python3 selftest.py

# ALWAYS run discover first for a new portal: probes the API, dumps JSON field names,
# writes _state/categories.json (category id -> name/slug).
python3 civic_mirror.py --config config.toml discover

python3 civic_mirror.py --config config.toml list-categories   # review the category map
python3 civic_mirror.py --config config.toml sync              # the main job: download new/changed files

# Search stage (separate; needs `pip install txtai pymupdf`)
python3 civic_index.py  --config config.toml --limit 50        # build/extend the txtai index (incremental)
python3 civic_search.py --config config.toml "your query"      # query it (-n, --category, --since/--until, --json)

# Useful flags
--max-pages 1     # cap work for a cautious first run / testing
--recheck         # re-download + re-hash everything (ignore the skip-by-metadata fast path)
--proxy URL       # repeatable; rotated round-robin (also `proxies=[...]` in config)
```

There is no build step and no lint config. `selftest.py` is a plain assert script (not pytest);
run it directly. It exercises slugify/date/extension helpers, `event_view` normalization,
partial/empty download detection, and the versioning + idempotency flow via a fake fetcher — add
new assertions there for any logic change.

## Architecture

The `sync` pipeline (`cmd_sync` → `self_handle_file`) is the core. Per event, per file:

1. **Idempotency / change detection** (`State.have_file_id` + `file_meta` table): if we already
   have the `file_id` and the API-reported size/modified are unchanged → skip with **no HTTP
   request issued**. This is the politeness guarantee — most CivicClerk re-uploads get a *new*
   `fileId` anyway, so they're naturally caught as new files.
2. **Download + verify** (`download_verified`): stream to a temp `.part-*` file, check against
   `Content-Length`, sha256-hash. Truncated/empty bodies raise `IncompleteDownload` and are
   discarded (re-fetched next run, never resumed).
3. **Content versioning** (`files` table, PK `(file_id, sha256)`): if the hash matches a version
   we already have, drop the temp and just touch `last_seen`. If the bytes are new, `os.replace`
   it atomically into place as an *additional* version — **existing files are never overwritten.**

Key components:

- **`Config`** (dataclass) — loaded from TOML by `load_config`, with CLI overrides merged in via
  the `pick()` helper. Derives `base`/`state_dir`/`db_path`/`lock_path`/`categories_path`.
- **`Fetcher`** — single `requests.Session` with throttle (`min_request_interval` + jitter),
  retry/backoff on 429/5xx, honours `Retry-After`, round-robin proxy rotation.
- **`CivicClerkClient`** — discovery against the OData-style `/v1/Events` endpoint (paged via
  `@odata.nextLink` or manual `$skip`), normalizes raw JSON through the **field map** into a
  stable `event_view`. The only confirmed-stable endpoint is the download URL:
  `/v1/Meetings/GetMeetingFileStream(fileId=<id>,plainText=false)`.
- **`State`** — SQLite at `<archive_root>/_state/state.sqlite`. Three tables: `files` (versions),
  `file_meta` (vendor size/modified for the skip fast-path), `runs` (per-run audit/stats).
- **`SingleInstanceLock`** — `fcntl.flock` on `_state/lock`; a second concurrent `sync` exits.

### The field map (the main portability mechanism)

The CivicClerk public API is undocumented and JSON field names vary between tenants.
`DEFAULT_FIELD_MAP` lists candidate keys per logical field; `first_present` picks the first key
present in the payload. **Do not hard-code tenant-specific field names** — if a tenant differs,
`discover` prints its actual JSON keys and the user overrides them under `[field_map]` in
config.toml. No code change should be needed to support a new municipality.

## Storage layout

```
<archive_root>/
├── _state/{state.sqlite, categories.json, lock}   # keep private; don't serve publicly
└── categories/<category-slug>-<categoryId>/
    └── <YYYY-MM-DD>__<event-slug>__evt<eventId>/
        └── <type>__f<fileId>__<title-slug>__<sha256[:10]>.<ext>
```

Folder/file names are human-readable slugs with numeric IDs appended for stability. Two versions
of the same `fileId` differ only in the `sha256[:10]` segment and coexist in the same folder.

## Conventions & gotchas

- Single-file design — prefer keeping new logic in `civic_mirror.py` rather than splitting, unless
  the change is substantial.
- One file failing must never abort a `sync` run (the per-file `try/except` in `cmd_sync` is
  load-bearing). Runs always record final stats/status in the `runs` table via `finish_run`.
- Scheduling is intentionally external (systemd). Units live at the repo root — `civic-mirror.service`
  (`Type=oneshot sync`) and `civic-mirror.timer` — though the README refers to them as `systemd/`.
- `coerce_id` / `coerce_name` exist because category fields arrive sometimes as a scalar and
  sometimes as a nested `{id, name}` object — preserve that flexibility.
