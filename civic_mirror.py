#!/usr/bin/env python3
"""
civic_mirror.py — a polite, idempotent mirror of a CivicClerk public portal.

WHAT THIS DOES (and only this):
  1. Connects to a CivicClerk "Select" public API (e.g. brooklinema.api.civicclerk.com).
  2. Discovers categories (boards/committees), events (meetings), and their files.
  3. Downloads every public file, verifying each download is complete and intact.
  4. Stores them in a plain directory tree that is human-readable and servable
     as a static HTTP listing (nginx autoindex, `python -m http.server`, etc.).

WHAT THIS DOES NOT DO (by design — separate concerns):
  - No PDF->text, no search, no semantic indexing.
  - No scheduling (run it from a systemd timer / cron — see README).
  - No browse UI beyond what your web server's directory listing gives you.

KEY PROPERTIES:
  - Idempotent: re-running changes nothing if nothing changed upstream.
  - Versioned: if a file's *content* changes, BOTH versions are kept (never overwritten).
    Distinct versions are distinguished by a short content hash in the filename.
  - Polite: rate-limited, retries with backoff, honours Retry-After, optional proxy
    rotation for when you get rate-limited.
  - Safe: downloads to a temp file, verifies length + hash, then atomically moves into
    place. Partial/truncated downloads are detected and discarded (re-fetched, not resumed).
  - Single-flighted: a file lock prevents two runs from clobbering each other.
  - Portable: the CivicClerk subdomain is configuration. Category IDs are *discovered*,
    never hard-coded, so the same script works for any CivicClerk municipality.

API NOTES / THINGS TO VERIFY FOR A NEW MUNICIPALITY:
  The CivicClerk Select public API is OData-style and undocumented. The file-download
  endpoint is confirmed:
      GET https://{portal}.api.civicclerk.com/v1/Meetings/GetMeetingFileStream(fileId={id},plainText=false)
  The discovery endpoints and JSON field names can vary slightly between tenants/versions.
  Rather than hard-code them, this script reads them through a FIELD MAP (see config) and
  ships a `discover` command that dumps the raw JSON so you can confirm/override the mapping
  before your first real `sync`.  ALWAYS run `discover` first for a new portal.

Requires: Python 3.11+ (tomllib) and `requests`.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as futures_wait
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    print("This script needs Python 3.11+ (for tomllib).", file=sys.stderr)
    raise

try:
    import requests
except ModuleNotFoundError:  # pragma: no cover
    print("Missing dependency: pip install requests", file=sys.stderr)
    raise

try:
    import fcntl  # POSIX only; used for the single-instance lock
except ModuleNotFoundError:  # pragma: no cover
    fcntl = None


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

# Default candidate keys for each logical field. The first key that is present in
# the JSON wins. Override any of these in config.toml under [field_map] if your
# tenant uses different names (run `discover` to find out what yours uses).
DEFAULT_FIELD_MAP: dict[str, list[str]] = {
    "event_id": ["id", "eventId"],
    "event_name": ["eventName", "name", "title"],
    "event_date": ["startDateTime", "eventDate", "startDate", "date"],
    "category_id": ["categoryId", "eventCategoryId", "categoryID"],
    "category_name": ["categoryName", "category"],
    # The collection of files attached to an event (often needs $expand):
    "event_files": ["publishedFiles", "files", "eventFiles", "documents"],
    "file_id": ["fileId", "id"],
    "file_name": ["name", "fileName", "title"],
    # Authoritative stored-object URL (e.g. "stream/<TENANT>/<uuid>.pdf"); carries
    # the real extension, unlike the human file *name* which is a meeting title.
    "file_url": ["url", "streamUrl", "downloadUrl", "href"],
    "file_type": ["type", "fileType", "categoryName", "templateName"],
    "file_size": ["fileSize", "size", "length", "contentLength"],
    "file_modified": ["lastModified", "modifiedDate", "publishDate", "dateModified"],
}


@dataclasses.dataclass
class Config:
    portal: str                       # e.g. "brooklinema"  -> brooklinema.api.civicclerk.com
    archive_root: Path
    api_base: str = ""                # derived if empty
    download_param_plaintext: str = "false"
    expand_files: bool = False        # CivicClerk inlines publishedFiles already; $expand 400s
    page_size: int = 100              # OData $top per page
    max_pages: int = 0                # 0 = unlimited
    workers: int = 1                  # parallel file downloads (1 = sequential). Pair with a rotating proxy.
    # Politeness / networking
    min_request_interval: float = 2.5  # seconds between requests (plus jitter), PER worker; CivicClerk 429s near ~1/s
    jitter: float = 0.4
    timeout: float = 60.0
    max_retries: int = 5
    backoff_base: float = 2.0
    user_agent: str = ("civic-mirror/1.0 (+https://example.org/civic-mirror; "
                       "public-records archival bot)")
    proxies: list[str] = dataclasses.field(default_factory=list)  # rotated round-robin
    # Behaviour
    recheck: bool = False             # re-verify files we already have (HEAD/GET + hash)
    field_map: dict[str, list[str]] = dataclasses.field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_FIELD_MAP.items()}
    )

    @property
    def base(self) -> str:
        return self.api_base or f"https://{self.portal}.api.civicclerk.com"

    @property
    def state_dir(self) -> Path:
        return self.archive_root / "_state"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.sqlite"

    @property
    def lock_path(self) -> Path:
        return self.state_dir / "lock"

    @property
    def categories_path(self) -> Path:
        return self.state_dir / "categories.json"


def load_config(path: Optional[str], overrides: dict[str, Any]) -> Config:
    data: dict[str, Any] = {}
    if path:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)

    field_map = {k: list(v) for k, v in DEFAULT_FIELD_MAP.items()}
    for key, vals in (data.get("field_map") or {}).items():
        field_map[key] = list(vals)

    def pick(name, default):
        if overrides.get(name) is not None:
            return overrides[name]
        return data.get(name, default)

    portal = pick("portal", None)
    archive_root = pick("archive_root", None)
    if not portal or not archive_root:
        raise SystemExit("Config error: both `portal` and `archive_root` are required "
                         "(set them in config.toml or pass --portal/--archive-root).")

    cfg = Config(
        portal=portal,
        archive_root=Path(archive_root).expanduser().resolve(),
        api_base=pick("api_base", ""),
        download_param_plaintext=str(pick("download_param_plaintext", "false")),
        expand_files=bool(pick("expand_files", True)),
        page_size=int(pick("page_size", 100)),
        max_pages=int(pick("max_pages", 0)),
        workers=max(1, int(pick("workers", 1))),
        min_request_interval=float(pick("min_request_interval", 2.5)),
        jitter=float(pick("jitter", 0.4)),
        timeout=float(pick("timeout", 60.0)),
        max_retries=int(pick("max_retries", 5)),
        backoff_base=float(pick("backoff_base", 2.0)),
        user_agent=str(pick("user_agent", Config.user_agent)),
        proxies=list(pick("proxies", []) or []),
        recheck=bool(pick("recheck", False)),
        field_map=field_map,
    )
    return cfg


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def slugify(value: str, maxlen: int = 60) -> str:
    """Lowercase ASCII slug safe for filenames and URLs."""
    if not value:
        return "untitled"
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    value = re.sub(r"-{2,}", "-", value)
    if len(value) > maxlen:
        value = value[:maxlen].rstrip("-")
    return value or "untitled"


def first_present(obj: dict, keys: Iterable[str]) -> Any:
    """Return obj[key] for the first key that exists (and is not None)."""
    for k in keys:
        if isinstance(obj, dict) and obj.get(k) is not None:
            return obj[k]
    return None


def coerce_name(value: Any) -> Optional[str]:
    """Category fields are sometimes a string, sometimes a nested {id,name} object."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("name") or value.get("title") or value.get("displayName")
    return str(value)


def coerce_id(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, (int,)):
        return value
    if isinstance(value, dict):
        v = value.get("id") or value.get("Id")
        return int(v) if v is not None else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def date_prefix(raw: Any) -> str:
    """Best-effort YYYY-MM-DD from an ISO-ish date string."""
    if not raw or not isinstance(raw, str):
        return "0000-00-00"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
    return m.group(0) if m else "0000-00-00"


# Extensions we'll trust when parsed from a name or URL path. A meeting title like
# "Agenda 5-18.2026" would otherwise yield ".2026"; only real document types count.
KNOWN_EXTENSIONS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".rtf", ".csv", ".html", ".htm", ".xml", ".json",
    ".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".bmp", ".zip",
})


def _ext_from_path(value: Optional[str]) -> str:
    """Known extension parsed from a filename/URL path, else "" (query/fragment stripped)."""
    if not value:
        return ""
    path = value.split("?", 1)[0].split("#", 1)[0]
    suffix = Path(path).suffix.lower()
    return suffix if suffix in KNOWN_EXTENSIONS else ""


def detect_extension(file_name: Optional[str], content_type: Optional[str],
                     head: bytes, file_url: Optional[str] = None) -> str:
    """Figure out a sensible extension, most-reliable source first.

    The vendor's stored-object URL (e.g. "stream/<TENANT>/<uuid>.pdf") is
    authoritative. The human file *name* is a meeting title that often ends in a
    date like "5-18.2026", so it's only trusted as a last resort and only when its
    suffix is a real document extension.
    """
    # 1. The stored object's URL path — the most trustworthy source.
    ext = _ext_from_path(file_url)
    if ext:
        return ext
    # 2. The download response's Content-Type.
    ct = (content_type or "").split(";")[0].strip().lower()
    ct_map = {
        "application/pdf": ".pdf",
        "application/msword": ".doc",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/vnd.ms-excel": ".xls",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
        "text/plain": ".txt",
        "text/html": ".html",
        "image/jpeg": ".jpg",
        "image/png": ".png",
    }
    if ct in ct_map:
        return ct_map[ct]
    # 3. Magic bytes.
    if head[:5] == b"%PDF-":
        return ".pdf"
    if head[:4] == b"PK\x03\x04":
        return ".zip"  # also docx/xlsx containers; URL/name usually disambiguates
    # 4. Last resort: a *known* extension embedded in the human file name.
    ext = _ext_from_path(file_name)
    if ext:
        return ext
    return ".bin"


# --------------------------------------------------------------------------- #
# HTTP fetcher: rate limiting, retries/backoff, proxy rotation
# --------------------------------------------------------------------------- #

class Fetcher:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": cfg.user_agent,
                                     "Accept": "application/json"})
        self._proxy_idx = 0
        self._proxy_lock = threading.Lock()
        # Throttle is per-worker: each thread spaces out ITS OWN requests by
        # min_request_interval. With N workers (and a rotating proxy) that allows up
        # to N requests in flight, each exiting a different IP. requests.Session is
        # safe to share across threads (urllib3 pools the connections).
        self._local = threading.local()

    def _proxies(self) -> Optional[dict]:
        if not self.cfg.proxies:
            return None
        with self._proxy_lock:
            proxy = self.cfg.proxies[self._proxy_idx % len(self.cfg.proxies)]
            self._proxy_idx += 1
        return {"http": proxy, "https": proxy}

    def _throttle(self) -> None:
        wait = self.cfg.min_request_interval + random.uniform(0, self.cfg.jitter)
        last = getattr(self._local, "last_request", 0.0)
        elapsed = time.monotonic() - last
        if elapsed < wait:
            time.sleep(wait - elapsed)
        self._local.last_request = time.monotonic()

    def request(self, method: str, url: str, *, stream: bool = False,
                accept: str = "application/json") -> requests.Response:
        """A single request with throttle + retry/backoff. Caller handles the body."""
        last_reason: Optional[str] = None
        for attempt in range(1, self.cfg.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.request(
                    method, url, stream=stream, timeout=self.cfg.timeout,
                    proxies=self._proxies(), headers={"Accept": accept},
                )
            except requests.RequestException as exc:
                last_reason = f"{type(exc).__name__}: {exc}"
                self._sleep_backoff(attempt)
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                last_reason = f"HTTP {resp.status_code}"  # e.g. 429 rate-limit (transient)
                retry_after = resp.headers.get("Retry-After")
                if resp.status_code == 429 and retry_after and retry_after.isdigit():
                    time.sleep(min(int(retry_after), 120))
                else:
                    self._sleep_backoff(attempt)
                resp.close()
                continue

            return resp

        raise RuntimeError(f"{method} {url} failed after {self.cfg.max_retries} "
                           f"attempts ({last_reason})")

    def _sleep_backoff(self, attempt: int) -> None:
        delay = (self.cfg.backoff_base ** (attempt - 1)) + random.uniform(0, 1)
        time.sleep(min(delay, 120))

    def get_json(self, url: str) -> dict:
        resp = self.request("GET", url, accept="application/json")
        resp.raise_for_status()
        return resp.json()


# --------------------------------------------------------------------------- #
# CivicClerk API client (discovery)
# --------------------------------------------------------------------------- #

class CivicClerkClient:
    def __init__(self, cfg: Config, fetcher: Fetcher):
        self.cfg = cfg
        self.f = fetcher
        self.fm = cfg.field_map

    # -- events listing (paged OData) -------------------------------------- #
    def iter_events(self) -> Iterator[dict]:
        """Page the full event listing via $skip.

        We deliberately do NOT follow CivicClerk's @odata.nextLink: its cursor is
        doubly broken — it decrements $top by each page's row count (truncating the
        listing to the originally-requested $top), and after the oldest event it wraps
        back to the top instead of ending, so a run re-scans forever. Plain $skip is
        deterministic: the server caps a page at its own max, we advance by the rows
        actually returned, and it cleanly returns an empty page once past the last event.
        """
        base = self.cfg.base.rstrip("/")
        expand = ""
        if self.cfg.expand_files:
            # try the first candidate collection name for $expand
            expand = f"&$expand={self.fm['event_files'][0]}"
        page = 0
        skip = 0
        seen_any = False
        while True:
            url = (f"{base}/v1/Events?$orderby={self.fm['event_date'][0]}"
                   f"%20desc&$top={self.cfg.page_size}&$skip={skip}{expand}")
            data = self.f.get_json(url)
            items = data.get("value") if isinstance(data, dict) else data
            if items is None and isinstance(data, list):
                items = data
            items = items or []
            if not items:
                break  # past the last event -> clean end
            for item in items:
                seen_any = True
                yield item
            skip += len(items)  # advance by rows actually returned (server may cap a page)
            page += 1
            if self.cfg.max_pages and page >= self.cfg.max_pages:
                break
        if not seen_any:
            raise RuntimeError(
                "No events returned. The /v1/Events endpoint or field names may differ "
                "for this portal. Run the `discover` command and adjust [field_map] in "
                "your config.")

    # -- normalisation ----------------------------------------------------- #
    def event_view(self, raw: dict) -> dict:
        cat_id = coerce_id(first_present(raw, self.fm["category_id"]))
        cat_name = coerce_name(first_present(raw, self.fm["category_name"]))
        return {
            "event_id": coerce_id(first_present(raw, self.fm["event_id"])),
            "event_name": coerce_name(first_present(raw, self.fm["event_name"])) or "event",
            "event_date": date_prefix(first_present(raw, self.fm["event_date"])),
            "category_id": cat_id,
            "category_name": cat_name or (f"category-{cat_id}" if cat_id is not None
                                          else "uncategorized"),
            "files": self._files_of(raw),
            "_raw": raw,
        }

    def _files_of(self, raw: dict) -> list[dict]:
        files_raw = first_present(raw, self.fm["event_files"]) or []
        if isinstance(files_raw, dict):  # sometimes wrapped {"value":[...]}
            files_raw = files_raw.get("value", [])
        out = []
        for fr in files_raw:
            if not isinstance(fr, dict):
                continue
            out.append({
                "file_id": coerce_id(first_present(fr, self.fm["file_id"])),
                "file_name": coerce_name(first_present(fr, self.fm["file_name"])),
                "file_type": coerce_name(first_present(fr, self.fm["file_type"])) or "file",
                "file_url": first_present(fr, self.fm["file_url"]),
                "size": first_present(fr, self.fm["file_size"]),
                "modified": first_present(fr, self.fm["file_modified"]),
                "_raw": fr,
            })
        return out

    def download_url(self, file_id: int) -> str:
        base = self.cfg.base.rstrip("/")
        return (f"{base}/v1/Meetings/GetMeetingFileStream"
                f"(fileId={file_id},plainText={self.cfg.download_param_plaintext})")


# --------------------------------------------------------------------------- #
# State (SQLite): idempotency, versioning, audit
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    file_id        INTEGER NOT NULL,
    sha256         TEXT    NOT NULL,
    category_id    INTEGER,
    category_slug  TEXT,
    event_id       INTEGER,
    stored_path    TEXT    NOT NULL,
    bytes          INTEGER,
    content_type   TEXT,
    source_url     TEXT,
    first_seen     TEXT,
    last_seen      TEXT,
    PRIMARY KEY (file_id, sha256)
);
CREATE TABLE IF NOT EXISTS file_meta (
    file_id        INTEGER PRIMARY KEY,
    vendor_size    INTEGER,
    vendor_modified TEXT,
    last_checked   TEXT
);
-- Files the server has metadata for but no bytes behind (HTTP 200, 0-byte body).
-- Recorded so we stop re-requesting them every run. Keyed like file_meta so a vendor
-- re-upload (changed size/modified) re-triggers a download; --recheck ignores this.
CREATE TABLE IF NOT EXISTS file_unavailable (
    file_id        INTEGER PRIMARY KEY,
    reason         TEXT,
    vendor_size    INTEGER,
    vendor_modified TEXT,
    first_seen     TEXT,
    last_checked   TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT,
    finished_at  TEXT,
    events_seen  INTEGER DEFAULT 0,
    files_seen   INTEGER DEFAULT 0,
    downloaded   INTEGER DEFAULT 0,
    new_versions INTEGER DEFAULT 0,
    skipped      INTEGER DEFAULT 0,
    failed       INTEGER DEFAULT 0,
    status       TEXT
);
"""


class State:
    def __init__(self, db_path: Path):
        # check_same_thread=False + a process-wide lock lets worker threads share one
        # connection; WAL improves read/write concurrency. Every method below holds
        # self._lock, so all access is serialized (DB ops are tiny vs. the downloads).
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()
        self._lock = threading.RLock()

    def have_file_id(self, file_id: int) -> bool:
        with self._lock:
            cur = self.db.execute("SELECT 1 FROM files WHERE file_id=? LIMIT 1", (file_id,))
            return cur.fetchone() is not None

    def have_version(self, file_id: int, sha256: str) -> bool:
        with self._lock:
            cur = self.db.execute(
                "SELECT 1 FROM files WHERE file_id=? AND sha256=?", (file_id, sha256))
            return cur.fetchone() is not None

    def vendor_meta(self, file_id: int) -> Optional[sqlite3.Row]:
        with self._lock:
            cur = self.db.execute("SELECT * FROM file_meta WHERE file_id=?", (file_id,))
            return cur.fetchone()

    def unavailable_meta(self, file_id: int) -> Optional[sqlite3.Row]:
        with self._lock:
            cur = self.db.execute("SELECT * FROM file_unavailable WHERE file_id=?", (file_id,))
            return cur.fetchone()

    def mark_unavailable(self, file_id: int, reason: str, size, modified) -> None:
        now = now_iso()
        with self._lock:
            self.db.execute(
                "INSERT INTO file_unavailable(file_id,reason,vendor_size,vendor_modified,"
                "first_seen,last_checked) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(file_id) DO UPDATE SET reason=excluded.reason, "
                "vendor_size=excluded.vendor_size, vendor_modified=excluded.vendor_modified, "
                "last_checked=excluded.last_checked",
                (file_id, reason, size, str(modified) if modified is not None else None, now, now))
            self.db.commit()

    def upsert_vendor_meta(self, file_id: int, size, modified) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO file_meta(file_id,vendor_size,vendor_modified,last_checked) "
                "VALUES(?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET "
                "vendor_size=excluded.vendor_size, vendor_modified=excluded.vendor_modified, "
                "last_checked=excluded.last_checked",
                (file_id, size, str(modified) if modified is not None else None, now_iso()))
            self.db.commit()

    def record_version(self, **kw) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO files(file_id,sha256,category_id,category_slug,event_id,"
                "stored_path,bytes,content_type,source_url,first_seen,last_seen) "
                "VALUES(:file_id,:sha256,:category_id,:category_slug,:event_id,"
                ":stored_path,:bytes,:content_type,:source_url,:first_seen,:last_seen) "
                "ON CONFLICT(file_id,sha256) DO UPDATE SET last_seen=excluded.last_seen",
                kw)
            self.db.commit()

    def touch_seen(self, file_id: int, sha256: str) -> None:
        with self._lock:
            self.db.execute("UPDATE files SET last_seen=? WHERE file_id=? AND sha256=?",
                            (now_iso(), file_id, sha256))
            self.db.commit()

    def start_run(self) -> int:
        with self._lock:
            cur = self.db.execute("INSERT INTO runs(started_at,status) VALUES(?, 'running')",
                                  (now_iso(),))
            self.db.commit()
            return cur.lastrowid

    def finish_run(self, run_id: int, stats, status: str) -> None:
        with self._lock:
            self.db.execute(
                "UPDATE runs SET finished_at=?, events_seen=?, files_seen=?, downloaded=?, "
                "new_versions=?, skipped=?, failed=?, status=? WHERE id=?",
                (now_iso(), stats["events_seen"], stats["files_seen"], stats["downloaded"],
                 stats["new_versions"], stats["skipped"], stats["failed"], status, run_id))
            self.db.commit()

    def close(self) -> None:
        with self._lock:
            self.db.close()


class Stats:
    """Thread-safe run counters (workers increment these concurrently)."""
    _KEYS = ("events_seen", "files_seen", "downloaded", "new_versions", "skipped", "empty", "failed")

    def __init__(self):
        self._d = {k: 0 for k in self._KEYS}
        self._lock = threading.Lock()

    def incr(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._d[key] += n

    def __getitem__(self, key: str) -> int:      # lets finish_run read stats["..."]
        with self._lock:
            return self._d[key]

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._d)


# --------------------------------------------------------------------------- #
# Locking (single instance)
# --------------------------------------------------------------------------- #

class SingleInstanceLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fh = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "w")
        if fcntl is not None:
            try:
                fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self._fh.close()
                raise SystemExit("Another civic_mirror run holds the lock; exiting.")
        self._fh.write(f"pid={os.getpid()} started={now_iso()}\n")
        self._fh.flush()
        return self

    def __exit__(self, *exc):
        try:
            if self._fh and fcntl is not None:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
        finally:
            if self._fh:
                self._fh.close()


# --------------------------------------------------------------------------- #
# Downloading (complete + verified + atomic + hashed)
# --------------------------------------------------------------------------- #

class IncompleteDownload(Exception):
    """Body shorter than Content-Length — transient (truncated mid-stream); retry next run."""


class EmptyDownload(IncompleteDownload):
    """Server returned HTTP 200 with a 0-byte body — the file has no content behind it.
    Effectively permanent (the fileId exists in metadata but the vendor has no bytes)."""


def download_verified(fetcher: Fetcher, url: str, dest_dir: Path,
                      file_name_hint: Optional[str]) -> dict:
    """
    Download `url` to a temp file in dest_dir, verifying completeness, then return
    metadata WITHOUT yet moving it to a final name (the caller picks the name from
    the content hash). Raises IncompleteDownload on truncation.

    Returns: {tmp_path, sha256, bytes, content_type, head}
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest_dir / f".part-{os.getpid()}-{threading.get_ident()}-{random.randint(0, 1_000_000)}"
    resp = fetcher.request("GET", url, stream=True, accept="*/*")
    try:
        resp.raise_for_status()
        expected = resp.headers.get("Content-Length")
        expected = int(expected) if expected and expected.isdigit() else None
        content_type = resp.headers.get("Content-Type")
        hasher = hashlib.sha256()
        total = 0
        head = b""
        with open(tmp, "wb") as out:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                out.write(chunk)
                hasher.update(chunk)
                total += len(chunk)
                if len(head) < 8:
                    head += chunk[: 8 - len(head)]
    finally:
        resp.close()

    # Completeness checks -> detect partial/truncated downloads.
    if total == 0:
        tmp.unlink(missing_ok=True)
        raise EmptyDownload(f"empty body from {url}")
    if expected is not None and total != expected:
        tmp.unlink(missing_ok=True)
        raise IncompleteDownload(
            f"length mismatch from {url}: got {total} bytes, expected {expected}")

    return {
        "tmp_path": tmp,
        "sha256": hasher.hexdigest(),
        "bytes": total,
        "content_type": content_type,
        "head": head,
        "file_name_hint": file_name_hint,
    }


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_discover(cfg: Config, args) -> int:
    """Probe the API and print the raw shape so you can confirm [field_map]."""
    fetcher = Fetcher(cfg)
    client = CivicClerkClient(cfg, fetcher)
    base = cfg.base.rstrip("/")
    expand = f"&$expand={cfg.field_map['event_files'][0]}" if cfg.expand_files else ""
    sample_url = (f"{base}/v1/Events?$orderby={cfg.field_map['event_date'][0]}"
                  f"%20desc&$top=2{expand}")
    print(f"# API base : {base}")
    print(f"# Sample GET: {sample_url}\n")
    data = fetcher.get_json(sample_url)
    items = data.get("value") if isinstance(data, dict) else data
    if not items:
        print("No events returned. Endpoint/host may be wrong — verify your `portal`.")
        return 2

    print("## Top-level event keys (use these to fix [field_map] if needed):")
    print("   ", sorted(items[0].keys()))
    files = client._files_of(items[0])
    if files:
        print("\n## File keys (from first event's file collection):")
        print("   ", sorted(files[0]["_raw"].keys()))
    else:
        print("\n## No files embedded in the event payload.")
        print("   Your tenant may not support $expand, or uses a different collection")
        print("   name. Candidates tried:", cfg.field_map["event_files"])

    print("\n## Normalised view of first event:")
    ev = client.event_view(items[0])
    ev.pop("_raw", None)
    for f in ev["files"]:
        f.pop("_raw", None)
    print(json.dumps(ev, indent=2, default=str))

    # Build/refresh a category map (id -> name/slug) and save it.
    print("\n## Building category map (scanning events)...")
    cats: dict[int, str] = {}
    for raw in client.iter_events():
        ev = client.event_view(raw)
        if ev["category_id"] is not None:
            cats.setdefault(ev["category_id"], ev["category_name"])
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    catmap = {str(cid): {"name": name, "slug": slugify(name)}
              for cid, name in sorted(cats.items())}
    cfg.categories_path.write_text(json.dumps(catmap, indent=2))
    print(f"Discovered {len(catmap)} categories -> {cfg.categories_path}")
    for cid, info in catmap.items():
        print(f"  {cid:>6}  {info['slug']}")
    return 0


def event_dest_dir(cfg: Config, ev: dict) -> Path:
    """The on-disk folder for an event: categories/<cat-slug>-<id>/<date>__<slug>__evt<id>."""
    cat_slug = slugify(ev["category_name"])
    cat_id = ev["category_id"]
    # Human-readable folder: "select-board-12" (slug + id for stability)
    cat_dir_name = f"{cat_slug}-{cat_id}" if cat_id is not None else cat_slug
    event_dir_name = (f"{ev['event_date']}__{slugify(ev['event_name'])}"
                      f"__evt{ev['event_id']}")
    return cfg.archive_root / "categories" / cat_dir_name / event_dir_name


def handle_one_file(cfg, client, state, stats, fmeta, ev, dest_dir) -> None:
    """One file's full lifecycle, never raising — load-bearing so a worker/run can't abort."""
    stats.incr("files_seen")
    fid = fmeta["file_id"]
    if fid is None:
        stats.incr("skipped")
        return
    try:
        self_handle_file(cfg, client, state, stats, fmeta, ev, dest_dir,
                         ev["category_id"], slugify(ev["category_name"]))
    except Exception as exc:  # one file must not abort the run
        stats.incr("failed")
        print(f"[FAIL] file {fid}: {exc}", file=sys.stderr)


def cmd_sync(cfg: Config, args) -> int:
    fetcher = Fetcher(cfg)
    client = CivicClerkClient(cfg, fetcher)
    state = State(cfg.db_path)
    stats = Stats()
    run_id = state.start_run()
    status = "ok"
    workers = max(1, cfg.workers)
    try:
        if workers == 1:
            for raw in client.iter_events():
                ev = client.event_view(raw)
                stats.incr("events_seen")
                dest_dir = event_dest_dir(cfg, ev)
                for fmeta in ev["files"]:
                    handle_one_file(cfg, client, state, stats, fmeta, ev, dest_dir)
        else:
            # Parallel: stream events on the main thread, fan file downloads out to a
            # pool. Bound the in-flight futures so we don't buffer the whole archive.
            pending: set = set()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for raw in client.iter_events():
                    ev = client.event_view(raw)
                    stats.incr("events_seen")
                    dest_dir = event_dest_dir(cfg, ev)
                    for fmeta in ev["files"]:
                        pending.add(pool.submit(handle_one_file, cfg, client, state,
                                                stats, fmeta, ev, dest_dir))
                    if len(pending) >= workers * 8:
                        done, pending = futures_wait(pending, return_when=FIRST_COMPLETED)
                futures_wait(pending)  # drain the tail
    except KeyboardInterrupt:
        status = "interrupted"
    except Exception as exc:
        status = f"error: {exc}"
        print(f"[ERROR] run aborted: {exc}", file=sys.stderr)
    finally:
        state.finish_run(run_id, stats, status)
        state.close()

    print(json.dumps({"run": run_id, "status": status, **stats.snapshot()}, indent=2))
    return 0 if status == "ok" else 1


def self_handle_file(cfg, client, state, stats, fmeta, ev, dest_dir,
                     cat_id, cat_slug) -> None:
    """Decide whether to download, then store new content as a new version."""
    fid = fmeta["file_id"]
    size = fmeta.get("size")
    modified = fmeta.get("modified")

    def vendor_unchanged(prev) -> bool:
        return (
            prev is not None
            and (size is None or prev["vendor_size"] == size)
            and (modified is None or prev["vendor_modified"] == (str(modified)
                                                                 if modified else None))
        )

    # --- idempotency / change detection (avoid needless re-downloads) ----- #
    if not cfg.recheck:
        if state.have_file_id(fid) and vendor_unchanged(state.vendor_meta(fid)):
            stats.incr("skipped")
            return  # already mirrored, vendor unchanged; polite (no request issued)
        # Known zero-byte file (server has no bytes behind this id): don't re-request
        # it every run. A vendor re-upload changes size/modified and re-triggers below.
        if vendor_unchanged(state.unavailable_meta(fid)):
            stats.incr("skipped")
            return

    # --- download + verify completeness ----------------------------------- #
    url = client.download_url(fid)
    try:
        result = download_verified(fetcher=client.f, url=url, dest_dir=dest_dir,
                                   file_name_hint=fmeta.get("file_name"))
    except EmptyDownload:
        # 200 OK but 0 bytes: record it so future runs skip it instead of failing.
        newly = state.unavailable_meta(fid) is None
        state.mark_unavailable(fid, "empty body (0 bytes from server)", size, modified)
        stats.incr("empty")
        if newly:
            print(f"[EMPTY] file {fid}: server returned 0 bytes; recorded, will skip next run")
        return
    sha = result["sha256"]
    stats.incr("downloaded")

    # --- versioning: keep both if content changed ------------------------- #
    if state.have_version(fid, sha):
        # We already have this exact content. Drop the temp, refresh "seen".
        result["tmp_path"].unlink(missing_ok=True)
        state.touch_seen(fid, sha)
        state.upsert_vendor_meta(fid, size, modified)
        stats.incr("skipped")
        return

    ext = detect_extension(result["file_name_hint"], result["content_type"],
                           result["head"], file_url=fmeta.get("file_url"))
    raw_name = fmeta.get("file_name") or fmeta.get("file_type") or "file"
    name_ext = _ext_from_path(raw_name)               # only a *real* extension, not "5-18.2026"
    name_stem = raw_name[:-len(name_ext)] if name_ext else raw_name
    fname_slug = slugify(name_stem or raw_name)
    ftype_slug = slugify(fmeta.get("file_type") or "file")
    final_name = f"{ftype_slug}__f{fid}__{fname_slug}__{sha[:10]}{ext}"
    final_path = dest_dir / final_name

    # Atomic move into place (only after full verification).
    os.replace(result["tmp_path"], final_path)

    rel = final_path.relative_to(cfg.archive_root).as_posix()
    state.record_version(
        file_id=fid, sha256=sha, category_id=cat_id, category_slug=cat_slug,
        event_id=ev["event_id"], stored_path=rel, bytes=result["bytes"],
        content_type=result["content_type"], source_url=url,
        first_seen=now_iso(), last_seen=now_iso())
    state.upsert_vendor_meta(fid, size, modified)
    stats.incr("new_versions")
    print(f"[NEW] {rel}")


def cmd_list_categories(cfg: Config, args) -> int:
    if not cfg.categories_path.exists():
        print("No category map yet. Run `discover` first.", file=sys.stderr)
        return 2
    catmap = json.loads(cfg.categories_path.read_text())
    for cid, info in catmap.items():
        print(f"{cid:>6}  {info['slug']:<40}  {info['name']}")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Mirror a CivicClerk public portal (download-only).")
    p.add_argument("--config", help="Path to config.toml")
    p.add_argument("--portal", help="CivicClerk subdomain, e.g. brooklinema "
                                    "(overrides config)")
    p.add_argument("--archive-root", help="Where to store the mirror "
                                          "(overrides config)")
    p.add_argument("--proxy", action="append", dest="proxies",
                   help="Proxy URL (repeatable; rotated round-robin)")
    p.add_argument("--recheck", action="store_true",
                   help="Re-download/verify files we already have")
    p.add_argument("--max-pages", type=int, help="Limit event pages (for testing)")
    p.add_argument("--workers", type=int,
                   help="Parallel file downloads (default 1; pair with a rotating proxy)")

    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("discover", help="Probe API, print schema, build category map")
    sub.add_parser("sync", help="Download new/changed files (the main job)")
    sub.add_parser("list-categories", help="Print the discovered category map")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    overrides = {
        "portal": args.portal,
        "archive_root": args.archive_root,
        "proxies": args.proxies,
        "recheck": True if args.recheck else None,
        "max_pages": args.max_pages,
        "workers": args.workers,
    }
    overrides = {k: v for k, v in overrides.items() if v is not None}
    cfg = load_config(args.config, overrides)
    cfg.archive_root.mkdir(parents=True, exist_ok=True)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)

    if args.command == "discover":
        return cmd_discover(cfg, args)
    if args.command == "list-categories":
        return cmd_list_categories(cfg, args)
    if args.command == "sync":
        with SingleInstanceLock(cfg.lock_path):
            return cmd_sync(cfg, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
