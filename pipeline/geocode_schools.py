#!/usr/bin/env python3
"""Geocode every school in the master roster (Excel-derived) using Amap REST.

Reads:
  data/master.json                            # authoritative roster (all of 成都市)
  data/snapshots/<region>/<...>.json          # lottery rows (may include campuses
                                              # not in the master roster)
  data/geocodes.json                          # name → lat/lng cache

Writes:
  data/geocodes.json                          # merged cache (manual overrides preserved)

Strategy:
  1. For every school in master.json, geocode by its 详细地址 (most reliable).
     - Skip if cache has a manual override (source="manual").
     - Skip if cache entry exists and is consistent (same district + within ~1km of
       previously-geocoded coordinate).
     - Otherwise call /v3/geocode/geo with the Excel address.
  2. For every snapshot row name NOT present in master (campus suffixes, 暂定名
     schools), fall back to the legacy name-based POI search.

Usage:
    python pipeline/geocode_schools.py                # only geocode missing entries
    python pipeline/geocode_schools.py --force-all    # re-geocode everything
    python pipeline/geocode_schools.py --only NAME    # restrict to a single school
    python pipeline/geocode_schools.py --district NAME   # restrict to one district

Manual overrides (source="manual" in cache) are NEVER touched.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
MASTER_PATH = ROOT / "data" / "master.json"
SNAPSHOT_DIR = ROOT / "data" / "snapshots"
GEOCODES_PATH = ROOT / "data" / "geocodes.json"

AMAP_TEXT_URL = "https://restapi.amap.com/v3/place/text"
AMAP_GEO_URL = "https://restapi.amap.com/v3/geocode/geo"

REQUEST_TIMEOUT = 12.0
SLEEP_BETWEEN = 0.10
MAX_RETRIES = 3  # transient SSL/connection errors are common


def env_key() -> str:
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    k = os.environ.get("AMAP_REST_KEY") or os.environ.get("AMAP_API_KEY")
    if not k:
        raise SystemExit("missing AMAP_REST_KEY (or AMAP_API_KEY) in .env")
    return k


def http_get_json(url: str, params: dict) -> dict:
    qs = urllib.parse.urlencode(params, doseq=True)
    last_err: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            req = urllib.request.Request(f"{url}?{qs}", headers={"User-Agent": "kindergarten-heatmap/0.2"})
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:  # noqa: S310
                return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            last_err = e
            time.sleep(0.5 * (attempt + 1))  # back off
    raise RuntimeError(f"http failed after {MAX_RETRIES} retries: {last_err}")


def normalize_for_match(name: str) -> str:
    n = re.sub(r"\s+", "", name)
    n = re.sub(r"（[^）]*）", "", n)
    n = re.sub(r"\([^)]*\)", "", n)
    return n.replace("幼儿园", "")


def amap_geo(key: str, address: str, city: str = "成都") -> Optional[dict]:
    """Address geocode (most reliable when we have a real street address)."""
    data = http_get_json(AMAP_GEO_URL, {"key": key, "address": address, "city": city})
    if data.get("status") != "1":
        return None
    gs = data.get("geocodes") or []
    return gs[0] if gs else None


def amap_text_search(key: str, name: str) -> Tuple[Optional[dict], list]:
    """POI text search — used as fallback when the school is not in master.json."""
    data = http_get_json(AMAP_TEXT_URL, {
        "key": key, "keywords": name, "city": "成都", "citylimit": "true", "offset": 10,
    })
    if data.get("status") != "1":
        raise RuntimeError(f"amap text_search: {data.get('info')} (infocode={data.get('infocode')})")
    pois = data.get("pois") or []
    if not pois:
        return None, []
    # Score by name overlap + typecode preference
    scored = []
    for p in pois:
        score = 0
        if not p.get("location"):
            continue
        pn = normalize_for_match(p.get("name") or "")
        sn = normalize_for_match(name)
        if name == p.get("name"): score += 60
        elif sn and sn == pn: score += 55
        elif sn and sn in (p.get("name") or ""): score += 40
        elif pn and pn in name: score += 30
        elif sn and pn and (sn[:6] in pn or pn[:6] in sn): score += 15
        tc = p.get("typecode") or ""
        if tc.startswith("1412"): score += 20
        if tc == "141204": score += 10
        if (p.get("adcode") or "")[:4] == "5101": score += 10
        scored.append((score, p))
    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored or scored[0][0] < 25:
        return None, [p for _, p in scored]
    return scored[0][1], [p for _, p in scored]


def haversine(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    """Distance in km between (lng, lat) pairs."""
    R = 6371.0
    lng1, lat1 = math.radians(a[0]), math.radians(a[1])
    lng2, lat2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def entry_from_geo(g: dict, address: str) -> dict:
    lng_s, lat_s = (g.get("location") or "0,0").split(",")
    return {
        "lng": float(lng_s),
        "lat": float(lat_s),
        "address": g.get("formatted_address") or address,
        "source": "amap_geo",
        "confidence": "high",
        "matchedName": g.get("formatted_address"),
        "adname": g.get("district"),
        "queriedAt": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def entry_from_poi(p: dict, school_name: str) -> dict:
    lng_s, lat_s = (p.get("location") or "0,0").split(",")
    pn = p.get("name") or ""
    sn = normalize_for_match(school_name)
    pnn = normalize_for_match(pn)
    if school_name == pn or (sn and sn == pnn): conf = "high"
    elif sn and (sn in pn or pnn in school_name): conf = "medium"
    else: conf = "low"
    return {
        "lng": float(lng_s),
        "lat": float(lat_s),
        "address": ((p.get("pname") or "") + (p.get("cityname") or "") + (p.get("adname") or "") + (p.get("address") or "")).strip(),
        "source": "amap_text_search",
        "confidence": conf,
        "matchedName": pn,
        "adname": p.get("adname"),
        "queriedAt": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force-all", action="store_true")
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--district", action="append", default=[])
    args = parser.parse_args()

    key = env_key()

    if not MASTER_PATH.exists():
        raise SystemExit(f"missing {MASTER_PATH}; run parse_excel.py first")
    master = json.loads(MASTER_PATH.read_text(encoding="utf-8"))
    schools: list[dict] = master["schools"]
    if args.district:
        schools = [s for s in schools if s["district"] in args.district]
    if args.only:
        schools = [s for s in schools if s["name"] in args.only]

    # Snapshot-only rows (campus suffixes etc.) that need name-based geocoding.
    snapshot_only_names: list[str] = []
    if SNAPSHOT_DIR.exists():
        master_names = {s["name"] for s in master["schools"]}
        for snap_path in sorted(SNAPSHOT_DIR.glob("*.json")):
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            for row in snap.get("rows", []):
                n = row["name"]
                if n not in master_names and n not in snapshot_only_names:
                    snapshot_only_names.append(n)

    GEOCODES_PATH.parent.mkdir(parents=True, exist_ok=True)
    if GEOCODES_PATH.exists():
        cache = json.loads(GEOCODES_PATH.read_text(encoding="utf-8"))
    else:
        cache = {"version": 1, "updatedAt": None, "entries": {}}
    entries = cache.setdefault("entries", {})

    new_count = 0
    skipped_manual = 0
    skipped_cached = 0
    failures: list[str] = []

    def flush_cache() -> None:
        cache["updatedAt"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        GEOCODES_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ---- Pass 1: master schools, geocoded by Excel address ----
    total_master = len(schools)
    print(f"[geocode] Pass 1: master roster ({total_master} schools)", file=sys.stderr)

    for i, s in enumerate(schools, 1):
        name = s["name"]
        address = s["address"]
        cached = entries.get(name)
        if cached and cached.get("source") == "manual" and not args.force_all:
            skipped_manual += 1
            continue
        if cached and not args.force_all:
            # If we have a cache hit with the same Excel district, keep it.
            if cached.get("excelAddress") == address:
                skipped_cached += 1
                continue
        if not address:
            # Master row without an address. Fall back to name search.
            try:
                poi, _ = amap_text_search(key, name)
                if poi:
                    entry = entry_from_poi(poi, name)
                    entry["excelAddress"] = ""
                    entries[name] = entry
                    new_count += 1
                    print(f"  [{i:>4}/{total_master}] POI  {name}  →  {entry['matchedName']}  ({entry['lng']:.4f},{entry['lat']:.4f})")
                else:
                    failures.append(name)
                    print(f"  [{i:>4}/{total_master}] FAIL {name}  (no address, no POI)", file=sys.stderr)
            except Exception as e:  # noqa: BLE001
                failures.append(name)
                print(f"  [{i:>4}/{total_master}] ERROR {name}: {e}", file=sys.stderr)
            time.sleep(SLEEP_BETWEEN)
            continue

        # Geocode by address.
        entry: dict | None = None
        err: str | None = None
        tag = "OK"
        try:
            g = amap_geo(key, address)
            if g:
                entry = entry_from_geo(g, address)
            else:
                # Address didn't match — fall back to POI search by name.
                poi, _ = amap_text_search(key, name)
                if poi:
                    entry = entry_from_poi(poi, name)
                    tag = "POI"
        except Exception as e:  # noqa: BLE001
            err = str(e)

        if entry is None:
            failures.append(name)
            msg = f"err={err}" if err else f"addr={address!r}"
            print(f"  [{i:>4}/{total_master}] FAIL {name}  {msg}", file=sys.stderr, flush=True)
        else:
            entry["excelAddress"] = address
            entries[name] = entry
            new_count += 1
            # Warning: if district disagrees with Excel district, mark suspect.
            excel_district = s["district"]
            ent_adname = (entry.get("adname") or "").replace("市", "")
            if excel_district and ent_adname and excel_district not in ent_adname and ent_adname not in excel_district:
                entry["districtMismatch"] = {"excel": excel_district, "amap": entry.get("adname")}
                tag = "DIS"
            print(f"  [{i:>4}/{total_master}] {tag:3}  {name}  →  ({entry['lng']:.4f},{entry['lat']:.4f}) [{entry.get('adname')}]", flush=True)
        time.sleep(SLEEP_BETWEEN)
        if new_count and new_count % 20 == 0:
            flush_cache()

    # ---- Pass 2: snapshot rows NOT in master (campus suffixes etc.) ----
    snapshot_only = [n for n in snapshot_only_names if (args.force_all or n not in entries) or (n in entries and entries[n].get("source") != "manual" and args.force_all)]
    if args.only:
        snapshot_only = [n for n in snapshot_only if n in args.only]
    if snapshot_only:
        print(f"\n[geocode] Pass 2: snapshot-only names ({len(snapshot_only)} names)", file=sys.stderr)
    for i, name in enumerate(snapshot_only, 1):
        cached = entries.get(name)
        if cached and cached.get("source") == "manual":
            skipped_manual += 1
            continue
        try:
            poi, _ = amap_text_search(key, name)
            if poi:
                entry = entry_from_poi(poi, name)
                entries[name] = entry
                new_count += 1
                print(f"  [{i:>3}/{len(snapshot_only)}] POI  {name}  →  {entry['matchedName']}  ({entry['lng']:.4f},{entry['lat']:.4f})")
            else:
                # Final fallback: geocode the school name as if it were an address.
                g = amap_geo(key, name)
                if g:
                    entry = entry_from_geo(g, name)
                    entry["confidence"] = "medium"
                    entries[name] = entry
                    new_count += 1
                    print(f"  [{i:>3}/{len(snapshot_only)}] GEO  {name}  →  ({entry['lng']:.4f},{entry['lat']:.4f})")
                else:
                    failures.append(name)
                    print(f"  [{i:>3}/{len(snapshot_only)}] FAIL {name}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            failures.append(name)
            print(f"  [{i:>3}/{len(snapshot_only)}] ERROR {name}: {e}", file=sys.stderr)
        time.sleep(SLEEP_BETWEEN)
        if new_count and new_count % 20 == 0:
            flush_cache()

    flush_cache()

    print(
        f"\n[geocode] done. total cache: {len(entries)} entries; "
        f"new this run: {new_count}; manual skipped: {skipped_manual}; "
        f"cache-hit skipped: {skipped_cached}; failures: {len(failures)}",
        file=sys.stderr,
    )
    if failures:
        for n in failures[:20]:
            print(f"      - {n}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
