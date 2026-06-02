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
# A meeting title ending in a date must NOT become an extension; the stored-object
# URL is authoritative and the bogus ".2026"/".26" name suffix is ignored.
assert cm.detect_extension("PCAC Agenda Packet 5-18.2026", None, b"junk") == ".bin"
assert cm.detect_extension("Agenda 5-18.2026", None, b"",
                           file_url="stream/BROOKLINEMA/9e5e4cf0.pdf") == ".pdf"
assert cm.detect_extension("Agenda 6-3.26", "application/pdf", b"") == ".pdf"
assert cm.detect_extension(None, None, b"junk",
                           file_url="x/y.docx?token=abc") == ".docx"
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
      "lastModified": "2025-12-20T10:00:00Z",
      "url": "stream/BROOKLINEMA/9e5e4cf0-7436-4319-97d4-de86d84f75fd.pdf"},
     {"fileId": 27408, "name": "Packet.pdf", "type": "Agenda Packet"},
  ],
}
ev = client.event_view(raw)
assert ev["event_id"] == 14737
assert ev["event_date"] == "2025-12-23"
assert ev["category_id"] == 12 and ev["category_name"] == "Select Board"
assert len(ev["files"]) == 2 and ev["files"][0]["file_id"] == 27407
assert ev["files"][0]["file_url"].endswith("9e5e4cf0-7436-4319-97d4-de86d84f75fd.pdf")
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
    stats = cm.Stats()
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

# 4d) zero-byte file: server returns 200 + empty body -> recorded unavailable, not failed,
#     and skipped (no request) on the next run.
earch = pathlib.Path(tempfile.mkdtemp())
ecfg = cm.Config(portal="brooklinema", archive_root=earch)
ecfg.state_dir.mkdir(parents=True, exist_ok=True)
estate = cm.State(ecfg.db_path)
eclient = cm.CivicClerkClient(ecfg, fetcher=FakeFetcher(b"", clen=0))
efmeta = {"file_id": 99999, "file_name": "Gone.pdf", "file_type": "Agenda",
          "file_url": "stream/T/gone.pdf", "size": None, "modified": None}
eev = {"event_id": 1, "event_name": "M", "event_date": "2010-01-01",
       "category_id": 26, "category_name": "Select Board"}
edest = cm.event_dest_dir(ecfg, eev)
s = cm.Stats()
cm.self_handle_file(ecfg, eclient, estate, s, efmeta, eev, edest, 26, "select-board")
assert s["empty"] == 1 and s["failed"] == 0 and s["downloaded"] == 0, s.snapshot()
assert estate.unavailable_meta(99999) is not None, "empty file not recorded"
# second run: must skip without issuing a request (swap in a fetcher that would explode)
class BoomFetcher:
    def request(self, *a, **k): raise AssertionError("should not re-download a known-empty file")
eclient.f = BoomFetcher()
s2 = cm.Stats()
cm.self_handle_file(ecfg, eclient, estate, s2, efmeta, eev, edest, 26, "select-board")
assert s2["skipped"] == 1 and s2["empty"] == 0, s2.snapshot()
print("zero-byte file recorded + skipped on re-run OK")

# 5) parallel path: many distinct files handled concurrently through the thread-safe
#    Stats + State. Exercises locking, unique temp names, and correct counting.
from concurrent.futures import ThreadPoolExecutor
parch = pathlib.Path(tempfile.mkdtemp())
pcfg = cm.Config(portal="brooklinema", archive_root=parch, workers=4)
pcfg.state_dir.mkdir(parents=True, exist_ok=True)
pstate = cm.State(pcfg.db_path)
pclient = cm.CivicClerkClient(pcfg, fetcher=None)
pstats = cm.Stats()
N = 40
def one(i):
    # each thread gets its own fetcher so the fake bodies don't interleave
    body_i = b"%PDF-1.7 file " + str(i).encode() + b" " * 20
    pclient_local = cm.CivicClerkClient(pcfg, fetcher=FakeFetcher(body_i))
    fmeta = {"file_id": 50000+i, "file_name": f"Doc{i}.pdf", "file_type": "Agenda",
             "file_url": f"stream/T/{i}.pdf", "size": 100+i, "modified": "2026-01-01T00:00:00Z"}
    ev = {"event_id": 900+i, "event_name": "M", "event_date": "2026-01-01",
          "category_id": 7, "category_name": "Planning Board"}
    dest = cm.event_dest_dir(pcfg, ev)
    cm.handle_one_file(pcfg, pclient_local, pstate, pstats, fmeta, ev, dest)
with ThreadPoolExecutor(max_workers=pcfg.workers) as pool:
    list(pool.map(one, range(N)))
snap = pstats.snapshot()
assert snap["files_seen"] == N, snap
assert snap["new_versions"] == N and snap["downloaded"] == N, snap
assert snap["failed"] == 0, snap
on_disk = list(parch.glob("categories/*/*/*.pdf"))
assert len(on_disk) == N, (len(on_disk), N)
# no leftover temp parts from concurrent writers
assert not list(parch.glob("categories/*/*/.part-*")), "leftover temp files"
print(f"parallel path: {N} files via {pcfg.workers} workers, all stored, stats consistent OK")

# 6) index/search pure helpers (no PyMuPDF / txtai needed — imports there are lazy)
import civic_index as ci

# 6a) name parsing on representative real names
fn = ci.parse_file_name("agenda-packet__f27409__sb-12-23-25-packet-v2__5c14077e31.pdf")
assert fn["file_type"] == "agenda-packet", fn
assert fn["file_id"] == 27409, fn
assert fn["title_slug"] == "sb-12-23-25-packet-v2", fn
assert fn["sha10"] == "5c14077e31" and fn["ext"] == "pdf", fn
ed = ci.parse_event_dir("2025-12-23__select-board-special-meeting__evt14737")
assert ed["event_date"] == "2025-12-23", ed
assert ed["event_slug"] == "select-board-special-meeting", ed
assert ed["event_id"] == 14737, ed
assert ci.title_from_slug("sb-12-23-25-packet") == "sb 12 23 25 packet"
assert ci.doc_key(27409, "5c14077e31abc") == "27409:5c14077e31"
print("index name-parsing OK")

# 6b) chunking: bounded chunks, whitespace boundaries, empty -> none
assert ci.chunk_text("") == [] and ci.chunk_text("   \n ") == []
assert ci.chunk_text("short text") == ["short text"]
big = " ".join(["word"] * 2000)            # ~10k chars
parts = ci.chunk_text(big, max_chars=100)
assert len(parts) > 1 and all(len(p) <= 100 for p in parts), (len(parts), max(map(len, parts)))
assert "".join(p.replace(" ", "") for p in parts) == big.replace(" ", "")  # no chars lost
print("index chunking OK")

# 6c) snippet: centers on a hit, marks terms, bounded
snip = ci.make_snippet("The Select Board approved the annual budget for snow removal.",
                       "budget snow", width=40)
assert "**budget**" in snip and "**snow**" in snip, snip
assert len(snip) <= 40 + 8 + 2, snip   # width + markers + ellipses, roughly
assert ci.make_snippet("", "x") == ""
# no-hit query still returns a (truncated) snippet
assert ci.make_snippet("alpha beta gamma", "zzz", width=8).startswith("alpha")
print("index snippet OK")

print("\nALL SELFTESTS PASSED")
