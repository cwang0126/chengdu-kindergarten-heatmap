#!/usr/bin/env python3
"""Build data/latest.json by joining master.json + all snapshots + geocodes.

Pure stdlib — deterministic re-runnable transform. The OCR + geocode steps run
upstream.

Inputs:
  data/master.json                       # Excel-derived roster (every 成都市 幼儿园)
  data/snapshots/<district>.json         # one file per district (flat layout)
  data/geocodes.json                     # name → coords cache

Each snapshot file:
  { "district": "...", "rows": [
      { "name": "...", "type": "...", "planned": N, "registered": N,
        "notFull": bool, "rateText": "...", "lastUpdated": "ISO" } ] }

Output:
  data/latest.json                       # frontend-ready blob (all 成都市)

Merge rules:
  - Each school in master gets a record (district / street / address / nature / phone).
  - Snapshot rows are matched to master by exact normalized name.
  - Snapshot rows that don't match a master row (multi-campus suffixes like
    （南区）/（北区）/（总园）, 暂定名 schools, OCR misreads) are kept as
    standalone entries; if a sibling master entry exists (snapshot-name's parent
    minus the parens), the master entry is suppressed in favor of the campuses.
  - Schools without geocodes are logged + dropped from `schools` (they can't be
    placed on the map).

Usage:
    python pipeline/merge_snapshot.py
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
MASTER_PATH = ROOT / "data" / "master.json"
SNAPSHOT_DIR = ROOT / "data" / "snapshots"
GEOCODES_PATH = ROOT / "data" / "geocodes.json"
LATEST_PATH = ROOT / "data" / "latest.json"

CITY_NAME = "成都市"
OVERSUB_CAP = 5.0


def normalize_name(name: str) -> str:
    return re.sub(r"\s+", "", name or "")


def strip_parens(name: str) -> str:
    """Remove any （...） / (...) suffix → useful for matching campuses to their parent school."""
    n = re.sub(r"（[^）]*）\s*$", "", name)
    n = re.sub(r"\([^)]*\)\s*$", "", n)
    return n.strip()


def lottery_block(row: dict) -> dict:
    planned = int(row["planned"])
    registered = int(row["registered"])
    not_full = bool(row.get("notFull", False))
    if registered > 0 and not not_full:
        rate = min(planned / registered, 1.0)
    else:
        rate = 1.0
    oversub = min(registered / planned, OVERSUB_CAP) if planned > 0 else 0.0
    return {
        "planned": planned,
        "registered": registered,
        "notFull": not_full,
        "lotteryRate": round(rate, 4),
        "oversubRatio": round(oversub, 3),
        "rateText": row.get("rateText", ""),
        "lastUpdated": row.get("lastUpdated", ""),
    }


def load_geo(geo: dict) -> dict:
    """Index geocode cache by normalized name."""
    out = {}
    for name, entry in (geo.get("entries") or {}).items():
        out[normalize_name(name)] = entry
    return out


def to_school(master_row: dict, geo: dict, lottery: Optional[dict]) -> dict:
    out: dict = {
        "name": master_row["name"],
        "district": master_row["district"],
        "street": master_row.get("street", ""),
        "nature": master_row.get("nature", "unknown"),
        "phone": master_row.get("phone", ""),
        "address": master_row.get("address") or geo.get("address", ""),
        "location": {"lng": geo["lng"], "lat": geo["lat"]},
        "geocodeSource": geo.get("source", "unknown"),
        "geocodeConfidence": geo.get("confidence", "unknown"),
    }
    if geo.get("districtMismatch"):
        out["geocodeDistrictMismatch"] = geo["districtMismatch"]
    if lottery is not None:
        out["lottery"] = lottery
    return out


def to_snapshot_only_school(
    row: dict,
    district: str,
    geo: dict,
    lottery: dict,
    parent: Optional[dict],
) -> dict:
    """Build a school record for a snapshot row that has no exact master entry.

    If a 'parent' master entry was identified (snapshot name = parent name + campus
    suffix like （南区）), inherit its street + phone so the campus shows up in the
    right 街道 filter."""
    out: dict = {
        "name": row["name"],
        "district": district,
        "street": (parent or {}).get("street") or "",
        "nature": "公办园",  # lottery-eligible by construction
        "phone": (parent or {}).get("phone") or "",
        "address": geo.get("address", ""),
        "location": {"lng": geo["lng"], "lat": geo["lat"]},
        "geocodeSource": geo.get("source", "unknown"),
        "geocodeConfidence": geo.get("confidence", "unknown"),
        "snapshotOnly": True,
        "lottery": lottery,
    }
    if parent:
        out["campusOf"] = parent["name"]
    if geo.get("districtMismatch"):
        out["geocodeDistrictMismatch"] = geo["districtMismatch"]
    return out


def load_snapshots() -> dict[str, dict]:
    """Return {district: snapshot_blob} by globbing data/snapshots/*.json.

    The flat-per-district layout is the canonical format — see
    pipeline/migrate_snapshots.py for the migration that produced it."""
    out: dict[str, dict] = {}
    if not SNAPSHOT_DIR.exists():
        return out
    for p in sorted(SNAPSHOT_DIR.glob("*.json")):
        blob = json.loads(p.read_text(encoding="utf-8"))
        district = blob.get("district") or p.stem
        out[district] = blob
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args()

    if not MASTER_PATH.exists():
        raise SystemExit(f"missing {MASTER_PATH}; run parse_excel.py")
    master = json.loads(MASTER_PATH.read_text(encoding="utf-8"))
    master_schools: list[dict] = master["schools"]
    master_by_name = {normalize_name(s["name"]): s for s in master_schools}

    geocodes = json.loads(GEOCODES_PATH.read_text(encoding="utf-8")) if GEOCODES_PATH.exists() else {"entries": {}}
    geo_by_name = load_geo(geocodes)

    snapshots = load_snapshots()

    # Collect lottery per master school + standalone snapshot-only rows.
    lottery_by_name: dict[str, tuple[dict, str]] = {}  # name → (row, district)
    snapshot_only_rows: list[tuple[dict, str, Optional[dict]]] = []  # row, district, parent
    suppressed_master_names: set[str] = set()

    for district, snap in snapshots.items():
        for row in snap.get("rows", []):
            key = normalize_name(row["name"])
            if key in master_by_name:
                lottery_by_name[key] = (row, district)
            else:
                # Look for a parent master entry: strip parens off the snapshot
                # name and try to match the master roster (e.g. 和美实验幼儿园
                # （南区） → 和美实验幼儿园). If found, inherit street + phone.
                parent_key = normalize_name(strip_parens(row["name"]))
                parent = None
                if parent_key and parent_key != key and parent_key in master_by_name:
                    parent = master_by_name[parent_key]
                    suppressed_master_names.add(parent_key)
                snapshot_only_rows.append((row, district, parent))

    schools: list[dict] = []
    missing_geo: list[str] = []
    placed_master_count = 0
    placed_snap_only_count = 0
    suppressed = 0

    for m in master_schools:
        key = normalize_name(m["name"])
        if key in suppressed_master_names:
            suppressed += 1
            continue
        geo = geo_by_name.get(key)
        if not geo:
            missing_geo.append(m["name"])
            continue
        pair = lottery_by_name.get(key)
        lottery = lottery_block(pair[0]) if pair else None
        schools.append(to_school(m, geo, lottery))
        placed_master_count += 1

    for row, district, parent in snapshot_only_rows:
        key = normalize_name(row["name"])
        geo = geo_by_name.get(key)
        if not geo:
            missing_geo.append(row["name"])
            continue
        schools.append(to_snapshot_only_school(row, district, geo, lottery_block(row), parent))
        placed_snap_only_count += 1

    # Stats
    total = len(schools)
    with_lottery = sum(1 for s in schools if "lottery" in s)
    oversub = sum(1 for s in schools if s.get("lottery", {}).get("oversubRatio", 0) > 1.0)
    not_full = sum(1 for s in schools if s.get("lottery", {}).get("notFull"))
    by_nature: dict[str, int] = {}
    for s in schools:
        by_nature[s["nature"]] = by_nature.get(s["nature"], 0) + 1
    districts_with_lottery = sorted(set(snapshots.keys()))
    all_districts = sorted({s["district"] for s in schools})

    # Per-district latest update time = max(lastUpdated) over rows in that snapshot.
    snap_summary = []
    for d, snap in sorted(snapshots.items()):
        last = ""
        for r in snap.get("rows", []):
            lu = r.get("lastUpdated", "")
            if lu > last:
                last = lu
        snap_summary.append({"district": d, "lastUpdated": last, "rowCount": len(snap.get("rows", []))})

    latest = {
        "updatedAt": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "city": CITY_NAME,
        "snapshots": snap_summary,
        "districtsWithLottery": districts_with_lottery,
        "allDistricts": all_districts,
        "stats": {
            "totalSchools": total,
            "withLottery": with_lottery,
            "oversubscribed": oversub,
            "notFull": not_full,
            "missingGeocodes": len(missing_geo),
            "snapshotOnlyAdded": placed_snap_only_count,
            "masterSuppressed": suppressed,
            "byNature": by_nature,
        },
        "schools": schools,
    }

    LATEST_PATH.write_text(json.dumps(latest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"[merge] wrote {LATEST_PATH.relative_to(ROOT)}: "
        f"{total} schools ({with_lottery} with lottery, {oversub} oversub, {not_full} not-full); "
        f"missing geocode: {len(missing_geo)}; suppressed by campus-split: {suppressed}",
    )
    if missing_geo:
        print(f"[merge] {len(missing_geo)} schools missing geocode (skipped):", file=sys.stderr)
        for n in missing_geo[:25]:
            print(f"      - {n}", file=sys.stderr)
        if len(missing_geo) > 25:
            print(f"      ... and {len(missing_geo) - 25} more", file=sys.stderr)
    return 3 if missing_geo else 0


if __name__ == "__main__":
    sys.exit(main())
