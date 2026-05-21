#!/usr/bin/env python3
"""Migrate snapshots to the flat-per-district format.

Old layout:
    data/snapshots/<district>/<date>-<AM|PM>.json   (with sourceImage,
        ocrEngine, ocrCompletedAt, updateLabel at top-level)
    data/snapshots/INDEX.json

New layout:
    data/snapshots/<district>.json                  (one file per district,
        no OCR/process metadata at top-level; each row gets a lastUpdated)
    (no INDEX.json — merge_snapshot.py globs the directory directly)

Idempotent: re-running on already-migrated files is a no-op.
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SNAP_DIR = ROOT / "data" / "snapshots"


def migrate_district_dir(d: Path) -> tuple[Path, int]:
    """Pick the newest snapshot file in `d` (by name), strip process attrs,
    hoist ocrCompletedAt → per-row lastUpdated (only when row doesn't already
    have one), and write it to `<SNAP_DIR>/<district>.json`."""
    snaps = sorted([p for p in d.iterdir() if p.suffix == ".json"])
    if not snaps:
        return d / "(none)", 0
    newest = snaps[-1]
    blob = json.loads(newest.read_text(encoding="utf-8"))
    district = blob.get("district") or d.name
    completed_at = blob.get("ocrCompletedAt") or dt.datetime.now().astimezone().isoformat(timespec="seconds")
    rows = []
    for row in blob.get("rows", []):
        new_row = dict(row)
        if "lastUpdated" not in new_row:
            new_row["lastUpdated"] = completed_at
        rows.append(new_row)
    new_blob = {"district": district, "rows": rows}
    out = SNAP_DIR / f"{district}.json"
    out.write_text(json.dumps(new_blob, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out, len(rows)


def main() -> int:
    if not SNAP_DIR.exists():
        raise SystemExit(f"missing {SNAP_DIR}")

    # Migrate every district subdir.
    district_dirs = [p for p in SNAP_DIR.iterdir() if p.is_dir()]
    moved = []
    for d in district_dirs:
        out, n = migrate_district_dir(d)
        moved.append((d, out, n))
        print(f"[migrate] {d.relative_to(ROOT)} → {out.relative_to(ROOT)} ({n} rows)")

    # Archive the old per-district dirs (keep them on disk under .legacy/ so
    # the diff history isn't lost, but they're out of the way).
    legacy = SNAP_DIR / ".legacy"
    legacy.mkdir(exist_ok=True)
    for d in district_dirs:
        dest = legacy / d.name
        if dest.exists():
            shutil.rmtree(dest)
        shutil.move(str(d), str(dest))
        print(f"[migrate] archived {d.relative_to(ROOT)} → {dest.relative_to(ROOT)}")

    # Drop the now-obsolete INDEX.json (merge_snapshot.py will glob directly).
    idx = SNAP_DIR / "INDEX.json"
    if idx.exists():
        idx.rename(legacy / "INDEX.json")
        print(f"[migrate] archived {idx.relative_to(ROOT)} → {(legacy / 'INDEX.json').relative_to(ROOT)}")

    print(f"[migrate] done · {len(moved)} districts migrated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
