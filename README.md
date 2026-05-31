# civic-mirror

A small, dependency-light tool that mirrors a **CivicClerk public portal** (e.g.
`brooklinema.portal.civicclerk.com`) to a plain directory tree you can serve as a
static HTTP listing. **Download + store only** — search, OCR/PDF-to-text, and indexing
are deliberately out of scope and handled by separate tools on top of this mirror.

## What it guarantees

- **Idempotent.** Re-running downloads nothing if nothing changed upstream.
- **Versioned.** If a file's *content* changes, both versions are kept (never
  overwritten); versions are distinguished by a short content hash in the filename.
- **Complete downloads.** Each file is streamed to a temp file, checked against
  `Content-Length`, hashed, and only then atomically moved into place. Truncated/partial
  downloads are detected and discarded (re-fetched next run — not resumed).
- **Polite.** Rate limiting + jitter, retries with exponential backoff, honours
  `Retry-After`, and optional round-robin **proxy rotation** for when you're rate-limited.
- **Single-flighted.** A file lock (`flock`) prevents two runs from colliding.
- **Portable.** The CivicClerk subdomain is config; category IDs are *discovered*, not
  hard-coded, so the same script works for any CivicClerk municipality.

## Requirements

- Python **3.11+** (uses the stdlib `tomllib`)
- `pip install requests` (the only third-party dependency)

## Quick start

```bash
cp config.example.toml config.toml
# edit config.toml: set `portal` and `archive_root`

# 1) ALWAYS discover first for a new portal. This probes the API, prints the JSON
#    field names, and writes a category map (id -> human-readable name) you can review.
python3 civic_mirror.py --config config.toml discover

# 2) (optional) sanity-check the category map
python3 civic_mirror.py --config config.toml list-categories

# 3) run the mirror
python3 civic_mirror.py --config config.toml sync
```

For a first cautious run, cap the work: `--max-pages 1`.

## Storage layout (servable as a static HTTP listing)

```
<archive_root>/
├── _state/
│   ├── state.sqlite        # idempotency + versioning + per-run audit log
│   ├── categories.json     # discovered category id -> {name, slug}
│   └── lock                # single-instance lock
└── categories/
    └── select-board-12/                         # <category-slug>-<categoryId>
        └── 2025-12-23__select-board-special-meeting__evt14737/
            ├── agenda__f27407__agenda__a1b2c3d4e5.pdf
            └── agenda-packet__f27408__packet__9f8e7d6c5b.pdf
```

- Folder names are **human-readable** (the category slug) but keep the numeric ID
  appended for stability, so `select-board` is obvious while `…-12` stays unambiguous
  if two boards ever share a name or a board is renamed.
- File names: `<type>__f<fileId>__<title-slug>__<sha256[:10]>.<ext>`. Two versions of
  the same `fileId` simply differ in the hash segment and coexist in the same folder.

The tree contains nothing but the original files plus `_state/`. Don't expose `_state/`
publicly if you'd rather keep the DB private (see nginx snippet below).

## Serve it over HTTP

Quick/dev:
```bash
cd <archive_root> && python3 -m http.server 8080
```

nginx with directory autoindex (hides the state dir):
```nginx
server {
    listen 80;
    server_name mirror.example.org;
    root /srv/civic-mirror/brookline;
    autoindex on;
    autoindex_exact_size off;
    autoindex_localtime on;
    location /_state/ { deny all; }   # keep the sqlite DB / lock private
}
```

## How change detection works (and why it's polite)

On each `sync`, for every file the API lists:

1. If we already have that `fileId` **and** the API's reported size/modified date are
   unchanged → **skip with no request**. (Most re-uploads in CivicClerk get a *new*
   `fileId`, which is naturally captured as a new file.)
2. Otherwise download, verify, and hash. If the hash matches a version we already have,
   it's the same bytes → keep one copy. If it's new → store it as an additional version.

Force a full re-verify (re-download + re-hash everything) with `--recheck`.

## Rate limiting & proxies

Tune `min_request_interval`, `jitter`, `max_retries`, `backoff_base` in config. If the
source still rate-limits you, add proxies (rotated per request):

```bash
python3 civic_mirror.py --config config.toml --proxy http://a:8080 --proxy http://b:8080 sync
```
or set `proxies = [...]` in config.toml.

## Scheduling (left to systemd, on purpose)

The script does one pass and exits; scheduling is external. Example units are in
`systemd/`:

```bash
sudo cp civic_mirror.py /opt/civic-mirror/
sudo mkdir -p /etc/civic-mirror && sudo cp config.toml /etc/civic-mirror/
sudo cp systemd/civic-mirror.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now civic-mirror.timer
# inspect:
systemctl list-timers civic-mirror.timer
journalctl -u civic-mirror.service -n 50
```

Edit `OnCalendar` in the timer for `hourly` vs daily.

## Adapting to a different municipality / API quirks

The CivicClerk Select public API is undocumented and field names vary slightly between
tenants. The confirmed, stable part is the file-download endpoint:

```
GET https://<portal>.api.civicclerk.com/v1/Meetings/GetMeetingFileStream(fileId=<id>,plainText=false)
```

Discovery (listing events, their files, and categories) goes through a configurable
**field map**. If `discover` can't find events/files/categories, it prints the actual
JSON keys your tenant uses — copy them into `[field_map]` in `config.toml`. No code
changes needed.

## Run the self-tests

`selftest.py` exercises parsing, partial-download detection, idempotency, and versioning
entirely offline (no network):

```bash
python3 selftest.py
```

## Scope boundary

This tool produces a **robust mirror** and nothing more. PDF→text, search, and semantic
indexing read from this tree as a separate stage, so they can be rebuilt anytime without
re-downloading.
