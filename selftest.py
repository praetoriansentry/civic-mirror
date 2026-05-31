"""Exercise core logic without touching the network."""
import io, types, json, tempfile, pathlib
import civic_mirror as cm

# 1) helpers
assert cm.slugify("Select Board (Special!) Meeting") == "select-board-special-meeting"
assert cm.slugify("") == "untitled"
assert cm.date_prefix("2025-12-23T19:00:00Z") == "2025-12-23"
assert cm.detect_extension("agenda.PDF", None, b"") == ".pdf"
assert cm.detect_extension(None, "application/pdf", b"%PDF-1.7") == ".pdf"
assert cm.detect_extension(None, None, b"%PDF-aaa") == ".pdf"
assert cm.detect_extension(None, None, b"junk") == ".bin"
assert cm.coerce_name({"name":"Select Board"}) == "Select Board"
assert cm.coerce_id({"id": 12}) == 12
print("helpers OK")

# 2) event_view with Brookline-ish nested payload
cfg = cm.Config(portal="brooklinema", archive_root=pathlib.Path("/tmp/x"))
client = cm.CivicClerkClient(cfg, fetcher=None)
raw = {
  "id": 14737, "eventName": "Select Board Special Meeting",
  "startDateTime": "2025-12-23T19:00:00Z",
  "categoryId": 12, "categoryName": "Select Board",
  "publishedFiles": [
     {"fileId": 27407, "name": "Agenda.pdf", "type": "Agenda", "fileSize": 184213,
      "lastModified": "2025-12-20T10:00:00Z"},
     {"fileId": 27408, "name": "Packet.pdf", "type": "Agenda Packet"},
  ],
}
ev = client.event_view(raw)
assert ev["event_id"] == 14737
assert ev["event_date"] == "2025-12-23"
assert ev["category_id"] == 12 and ev["category_name"] == "Select Board"
assert len(ev["files"]) == 2 and ev["files"][0]["file_id"] == 27407
assert client.download_url(27407).endswith("GetMeetingFileStream(fileId=27407,plainText=false)")
print("event_view OK")

# 3) download + verify + versioning + idempotency, with a fake fetcher
class FakeResp:
    def __init__(self, body, ct="application/pdf", clen=None):
        self._body = body
        self.headers = {"Content-Type": ct}
        if clen is None: clen = len(body)
        if clen >= 0: self.headers["Content-Length"] = str(clen)
        self.status_code = 200
    def raise_for_status(self): pass
    def iter_content(self, chunk_size=65536):
        b = self._body
        for i in range(0, len(b), chunk_size):
            yield b[i:i+chunk_size]
    def close(self): pass

class FakeFetcher:
    def __init__(self, body, **kw): self.body = body; self.kw = kw
    def request(self, method, url, stream=False, accept="*/*"):
        return FakeResp(self.body, **self.kw)

# 3a) complete download
tmpd = pathlib.Path(tempfile.mkdtemp())
body = b"%PDF-1.7 hello world " * 50
res = cm.download_verified(FakeFetcher(body), "http://x/file", tmpd, "Agenda.pdf")
import hashlib
assert res["sha256"] == hashlib.sha256(body).hexdigest()
assert res["bytes"] == len(body)
print("download complete OK")

# 3b) truncated download (Content-Length says more than we send) -> IncompleteDownload
try:
    cm.download_verified(FakeFetcher(body, clen=len(body)+10), "http://x/f", tmpd, "a.pdf")
    raise SystemExit("FAIL: truncation not detected")
except cm.IncompleteDownload as e:
    print("partial-download detection OK:", str(e)[:40], "...")

# 3c) empty body -> IncompleteDownload
try:
    cm.download_verified(FakeFetcher(b"", clen=-1), "http://x/f", tmpd, "a.pdf")
    raise SystemExit("FAIL: empty not detected")
except cm.IncompleteDownload:
    print("empty-download detection OK")

# 4) full per-file flow incl. versioning (keep both) and idempotent skip
arch = pathlib.Path(tempfile.mkdtemp())
cfg = cm.Config(portal="brooklinema", archive_root=arch)
cfg.state_dir.mkdir(parents=True, exist_ok=True)
state = cm.State(cfg.db_path)
client = cm.CivicClerkClient(cfg, fetcher=None)

def run_file(body, size, modified):
    stats = dict(events_seen=0, files_seen=0, downloaded=0, new_versions=0, skipped=0, failed=0)
    client.f = FakeFetcher(body)
    fmeta = {"file_id": 27407, "file_name": "Agenda.pdf", "file_type": "Agenda",
             "size": size, "modified": modified}
    ev = {"event_id": 14737, "event_name":"Select Board Special Meeting",
          "event_date":"2025-12-23", "category_id":12, "category_name":"Select Board"}
    dest = arch / "categories" / "select-board-12" / "2025-12-23__x__evt14737"
    cm.self_handle_file(cfg, client, state, stats, fmeta, ev, dest, 12, "select-board")
    return stats

v1 = b"%PDF-1.7 version one " * 100
v2 = b"%PDF-1.7 VERSION TWO (edited) " * 100

s = run_file(v1, 2000, "2025-12-20T10:00:00Z"); assert s["new_versions"]==1, s
print("first download -> new version OK")
s = run_file(v1, 2000, "2025-12-20T10:00:00Z"); assert s["skipped"]==1 and s["downloaded"]==0, s
print("re-run, unchanged metadata -> skipped w/o download (idempotent+polite) OK")
# same fileId, content changed, vendor metadata changed -> keep BOTH
s = run_file(v2, 2200, "2025-12-22T09:00:00Z"); assert s["new_versions"]==1, s
print("changed content -> second version stored OK")

stored = sorted(p.name for p in (arch/"categories"/"select-board-12"/"2025-12-23__x__evt14737").glob("*.pdf"))
assert len(stored)==2, stored
print("both versions coexist:", stored)
print("\nALL SELFTESTS PASSED")
