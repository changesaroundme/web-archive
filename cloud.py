#!/usr/bin/env python3
"""Run the archive without a standing copy of it: the bucket is the archive.

    python cloud.py pull     before a batch: fetch what the batch compares against
    python cloud.py report   after a batch: print the health file as a run summary

On the Mac the archive folder holds every capture and document, and R2 is a
mirror. A GitHub runner starts empty, so `pull` builds just enough of the
folder for archive_page.py --due to behave the same:

  <root>/<page folder>/<newest capture>.pdf   each page's latest.pdf from the
                                              bucket, under the file name
                                              captures.json records: the
                                              baseline for the change check
  <root>/<page folder>/Attachments/.index.json   what the document fetcher knew
                                              (bucket key _state/<slug>/index.json)
  <root>/<page folder>/Attachments/<name>     an empty (sparse) stand-in of the
                                              right size for each document
                                              already in the bucket, so it is
                                              skipped, not downloaded again
  <root>/.placeholders.json                   the stand-ins, so the sync never
                                              uploads one

After the batch, r2sync (CAM_CLOUD=1) uploads what is new, saves each index
back under _state/, and adds the new captures and documents to archive.json
(the full history stays listed there; it is not rebuilt from the folder).

Configuration: the R2_* variables r2sync.py documents, CAM_ARCHIVE_ROOT and
CAM_CALENDARS_REPO.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import r2sync

import re

STATE_PREFIX = "_state/"
CAPTURE_KEY_RE = re.compile(r"^(.+)/(\d{4}-\d{2}-\d{2}-\d{4})\.pdf$")
FILE_KEY_RE = re.compile(r"^(.+)/files/(\d{4}-\d{2}-\d{2}-\d{4})/([^/]+)$")
PLACEHOLDERS = ".placeholders.json"


def state_key(slug: str) -> str:
    return f"{STATE_PREFIX}{slug}/index.json"


def _safe(name: str) -> bool:
    return bool(name) and "/" not in name and "\\" not in name and not name.startswith(".")


def _json(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _missing(e: Exception) -> bool:
    code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound")


def pull(root: Path, captures_path: Path, s3=None, bucket: str | None = None) -> dict:
    """Build the working folder. Returns counts: pages, baselines, stand-ins."""
    captures = _json(captures_path).get("sources", {})
    archive = _json(captures_path.parent / "archive.json").get("sources", {})
    bucket = bucket or os.environ["R2_BUCKET"]
    s3 = s3 or r2sync._client()
    root.mkdir(parents=True, exist_ok=True)
    # The bucket, not captures.json, says which capture is newest: captures.json
    # can be behind (it was committed by hand while the job ran on the Mac).
    newest: dict[str, str] = {}
    for key in r2sync.existing_keys(s3, bucket):
        m = CAPTURE_KEY_RE.match(key)
        if m and m.group(2) > newest.get(m.group(1), ""):
            newest[m.group(1)] = m.group(2)
    placeholders: list[str] = []
    counts = dict(pages=0, baselines=0, standins=0, indexes=0)
    for slug, entry in sorted(captures.items()):
        folder, name = entry.get("folder"), entry.get("file")
        if not (folder and name and _safe(folder) and _safe(name)):
            continue
        counts["pages"] += 1
        page_dir = root / folder
        page_dir.mkdir(parents=True, exist_ok=True)
        if slug in newest:
            title = r2sync.STAMP_RE.match(name)
            stamp = newest[slug]                                # 2026-12-01-0630 -> "2026-12-01 0630"
            name = f"{title.group(1) if title else folder} - {stamp[:10]} {stamp[11:]}.pdf"
        try:
            s3.download_file(bucket, f"{slug}/latest.pdf", str(page_dir / name))
            counts["baselines"] += 1
        except Exception as e:
            if not _missing(e):
                raise
            print(f"  {slug}: no latest.pdf in the bucket; the next capture is its first")
        index: dict = {}
        try:
            body = s3.get_object(Bucket=bucket, Key=state_key(slug))["Body"].read()
            index = json.loads(body)
            counts["indexes"] += 1
        except Exception as e:
            if not (_missing(e) or isinstance(e, ValueError)):
                raise
        sizes: dict[str, int] = {}
        for item in index.values():
            if isinstance(item, dict) and _safe(item.get("name", "")):
                sizes.setdefault(item["name"], int(item.get("size") or 0))
        for rec in archive.get(slug, {}).get("files", []):      # newest first
            if _safe(rec.get("name", "")):
                sizes.setdefault(rec["name"], int(rec.get("size") or 0))
        if not sizes and not index:
            continue
        att = page_dir / "Attachments"
        att.mkdir(exist_ok=True)
        if index:
            (att / ".index.json").write_text(json.dumps(index, indent=1, sort_keys=True) + "\n")
        for doc_name, size in sizes.items():
            path = att / doc_name
            with open(path, "wb") as f:
                f.truncate(size)                                # sparse: the size, none of the bytes
            placeholders.append(str(path.relative_to(root)))
            counts["standins"] += 1
    (root / PLACEHOLDERS).write_text(json.dumps(sorted(placeholders), indent=1) + "\n")
    print(f"Pulled {counts['baselines']} baseline capture(s) for {counts['pages']} page(s), "
          f"{counts['indexes']} document index(es), {counts['standins']} document stand-in(s)")
    return counts


def placeholders(root: Path) -> set[str]:
    """Absolute paths of the stand-ins `pull` made (empty on the Mac)."""
    try:
        return {str(root / rel) for rel in json.loads((root / PLACEHOLDERS).read_text())}
    except (OSError, ValueError):
        return set()


def report(health_path: Path) -> int:
    """Print the batch's health file; exit 1 only when the run could not save
    its work (so the workflow does not commit capture times for files that
    never reached the bucket)."""
    health = _json(health_path)
    if not health:
        print("No health file: the batch did not finish.")
        return 1
    print(f"Checked {health.get('checked', 0)}, updated {len(health.get('updated', []))}, "
          f"failed {len(health.get('failed', []))}, documents not fetched {health.get('documents_failed', 0)}")
    for item in health.get("failed", []):
        print(f"  failed: {item.get('slug')}: {item.get('error')}")
    if health.get("storage_error"):
        print(f"Storage: {health['storage_error']}")
        return 1
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    root = Path(os.environ.get("CAM_ARCHIVE_ROOT") or "/archive")
    cal = Path(os.environ.get("CAM_CALENDARS_REPO") or Path(__file__).resolve().parent.parent / "calendars")
    if cmd == "pull":
        pull(root, cal / "docs" / "captures.json")
    elif cmd == "report":
        sys.exit(report(Path(os.environ.get("CAM_HEALTH_FILE") or cal / "data" / "archive-health.json")))
    else:
        sys.exit(__doc__)
