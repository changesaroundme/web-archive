#!/usr/bin/env python3
"""Checks for cloud.py and r2sync's cloud mode: a runner that starts empty.

    python3 tests/test_cloud.py

No network: the bucket is a dictionary in memory. Covers the round trip the
GitHub job makes: pull a working copy, add a capture and a document as a
batch would, sync, and see that the history in archive.json is added to and
that no stand-in is ever uploaded.
"""
import contextlib, io, json, os, sys, tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cloud, r2sync                                                         # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))


class Missing(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class FakeS3:
    def __init__(self, objects):
        self.objects = dict(objects)          # key -> bytes
        self.uploads = []

    def get_paginator(self, _):
        outer = self

        class P:
            def paginate(self, Bucket):
                yield {"Contents": [{"Key": k, "Size": len(v)} for k, v in outer.objects.items()]}
        return P()

    def download_file(self, bucket, key, dest):
        if key not in self.objects:
            raise Missing(key)
        Path(dest).write_bytes(self.objects[key])

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise Missing(Key)
        return {"Body": io.BytesIO(self.objects[Key])}

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self.objects[key] = Path(path).read_bytes()
        self.uploads.append(key)


os.environ.update(R2_BUCKET="cam-archive", R2_PUBLIC_URL="https://archive.example.org", CAM_CLOUD="1")
URL = "https://archive.example.org/"

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    root, docs = tmp / "work", tmp / "calendars" / "docs"
    docs.mkdir(parents=True)
    captures_path = docs / "captures.json"
    captures_path.write_text(json.dumps({"sources": {
        "coa-plan": {"folder": "The Plan", "file": "The Plan - 2026-12-01 0630.pdf"},
        "coa-new": {"folder": "New Page", "file": "New Page - 2026-12-02 0630.pdf"},
        "coa-late": {"folder": "Late", "file": "Late - 2026-12-01 0630.pdf"},
        "coa-never": {"checked": "2026-12-01T12:00:00Z"}}}))
    history = {"sources": {"coa-plan": {
        "captures": [{"stamp": "2026-12-01-0630", "url": URL + "coa-plan/2026-12-01-0630.pdf", "size": 9},
                     {"stamp": "2026-11-01-0630", "url": URL + "coa-plan/2026-11-01-0630.pdf", "size": 8}],
        "files": [{"stamp": "2026-11-01-0630", "url": URL + "coa-plan/files/2026-11-01-0630/Report.pdf", "size": 500, "name": "Report.pdf"},
                  {"stamp": "2026-11-01-0630", "url": URL + "coa-plan/files/2026-11-01-0630/Map.pdf", "size": 300, "name": "Map.pdf"}],
        "latest_key": "coa-plan/2026-12-01-0630.pdf"}}}
    (docs / "archive.json").write_text(json.dumps(history))
    index = {"https://x/report": {"name": "Report.pdf", "size": 500, "fetched": "2026-11-01 0630", "sha256": "abc"}}
    bucket = {"coa-plan/latest.pdf": b"baseline!", "coa-plan/2026-12-01-0630.pdf": b"baseline!",
              "coa-plan/2026-11-01-0630.pdf": b"older...",
              "coa-late/2026-12-10-0631.pdf": b"newer than captures.json", "coa-late/latest.pdf": b"newer than captures.json", "coa-plan/files/2026-11-01-0630/Report.pdf": b"r" * 500,
              "coa-plan/files/2026-11-01-0630/Map.pdf": b"m" * 300,
              cloud.state_key("coa-plan"): json.dumps(index).encode()}
    s3 = FakeS3(bucket)
    r2sync._client = lambda: s3

    # ---- 1: pull
    with contextlib.redirect_stdout(io.StringIO()):
        counts = cloud.pull(root, captures_path, s3=s3, bucket="cam-archive")
    plan_dir = root / "The Plan"
    check("1a baseline lands under the name captures.json records",
          (plan_dir / "The Plan - 2026-12-01 0630.pdf").read_bytes() == b"baseline!")
    check("1b a page with nothing in the bucket yet is not an error",
          (root / "New Page").is_dir() and not list((root / "New Page").glob("*.pdf")) and counts["baselines"] == 2)
    check("1f the bucket, not a stale captures.json, names the baseline",
          [p.name for p in (root / "Late").glob("*.pdf")] == ["Late - 2026-12-10 0631.pdf"])
    att = plan_dir / "Attachments"
    check("1c the document index comes back", json.loads((att / ".index.json").read_text()) == index)
    check("1d stand-ins have the size and none of the bytes",
          (att / "Report.pdf").stat().st_size == 500 and (att / "Map.pdf").stat().st_size == 300
          and (att / "Report.pdf").read_bytes() == b"\0" * 500)
    check("1e stand-ins are listed", cloud.placeholders(root) == {str(att / "Report.pdf"), str(att / "Map.pdf")})

    # ---- 2: a batch adds a capture and a new document, then the sync
    (plan_dir / "The Plan - 2026-12-14 0630.pdf").write_bytes(b"changed page")
    (att / "Appendix.pdf").write_bytes(b"a" * 40)
    index["https://x/appendix"] = {"name": "Appendix.pdf", "size": 40, "fetched": "2026-12-14 0630"}
    (att / ".index.json").write_text(json.dumps(index))
    (root / "Old Title").mkdir()                                   # a folder no registry row names
    (root / "Old Title" / "Old Title - 2026-10-01 0630.pdf").write_bytes(b"stale")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        r2sync.sync(root, captures_path)
    new_keys = set(s3.uploads)
    check("2a the new capture and document go up", {"coa-plan/2026-12-14-0630.pdf", "coa-plan/files/2026-12-14-0630/Appendix.pdf"} <= new_keys,
          sorted(new_keys))
    check("2b latest.pdf is the new capture", s3.objects["coa-plan/latest.pdf"] == b"changed page")
    check("2c no stand-in is uploaded, and the real files are untouched",
          s3.objects["coa-plan/files/2026-11-01-0630/Report.pdf"] == b"r" * 500
          and not any(k.endswith(("Report.pdf", "Map.pdf")) for k in new_keys))
    check("2d a folder with no registry row is left alone", not any(k.startswith("_unlisted/") for k in s3.objects))
    check("2e the index is saved for the next run", json.loads(s3.objects[cloud.state_key("coa-plan")]) == index)
    after = json.loads((docs / "archive.json").read_text())["sources"]["coa-plan"]
    check("2f archive.json keeps the history and gains the new capture",
          [c["stamp"] for c in after["captures"]] == ["2026-12-14-0630", "2026-12-01-0630", "2026-11-01-0630"],
          [c["stamp"] for c in after["captures"]])
    check("2g ...and the new document, once", sorted(f["name"] for f in after["files"]) == ["Appendix.pdf", "Map.pdf", "Report.pdf"])
    late = json.loads((docs / "archive.json").read_text())["sources"].get("coa-late", {})
    check("2i a capture archive.json never heard of is added from the bucket",
          [c["stamp"] for c in late.get("captures", [])] == ["2026-12-10-0631"] and late.get("latest_key") == "coa-late/2026-12-10-0631.pdf", late)
    check("2h latest_key moves", after["latest_key"] == "coa-plan/2026-12-14-0630.pdf")

    # ---- 3: a second sync of the same working copy changes nothing
    s3.uploads.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        r2sync.sync(root, captures_path)
    again = json.loads((docs / "archive.json").read_text())["sources"]["coa-plan"]
    check("3a nothing is uploaded twice", [k for k in s3.uploads if not k.startswith("_state/")] == [], s3.uploads)
    check("3b archive.json lists nothing twice", again["captures"] == after["captures"] and again["files"] == after["files"])

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
