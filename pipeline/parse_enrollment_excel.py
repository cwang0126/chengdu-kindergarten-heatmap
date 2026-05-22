#!/usr/bin/env python3
"""Parse the per-district enrollment Excel → data/snapshots/<district>.json.

Input:
  data/source/成都幼儿园各区报名表_<date>_final.xlsx

The Excel has 23 sheets (one per 区/市/县). Each sheet schema:

    学校名称 | 办学类型 | 计划人数 | 当前报名人数 | 摇中概率

- 当前报名人数: integer OR literal "未报满" (= not oversubscribed).
- 摇中概率: float 0..1 from Excel; for 未报满 it is 1.

We emit one snapshot file per district, in the same schema OCR snapshots used,
so pipeline/merge_snapshot.py can consume them unchanged.

Filtering: only 办学类型 == "公办" rows are exported. The map/merge layer
currently assumes lottery-eligible rows are public schools; non-public rows
in this Excel can be considered in a future change.

Sheet → district name normalization:
    四川天府新区 → 天府新区
    成都高新区   → 高新区
    成都东部新区 → 东部新区
    (others unchanged)
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_XLSX = ROOT / "data" / "source" / "成都幼儿园各区报名表_2026.05.22_final.xlsx"
SNAPSHOT_DIR = ROOT / "data" / "snapshots"

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
RELNS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

SHEET_DISTRICT_OVERRIDE = {
    "四川天府新区": "天府新区",
    "成都高新区": "高新区",
    "成都东部新区": "东部新区",
}


def col_to_idx(letters: str) -> int:
    n = 0
    for c in letters:
        n = n * 26 + (ord(c) - ord("A") + 1)
    return n - 1


def load_strings(z: zipfile.ZipFile) -> list[str]:
    out: list[str] = []
    sst = ET.fromstring(z.read("xl/sharedStrings.xml"))
    for si in sst.findall(f"{NS}si"):
        ts = si.findall(f".//{NS}t")
        out.append("".join((t.text or "") for t in ts))
    return out


def sheet_paths(z: zipfile.ZipFile) -> dict[str, str]:
    rels = {
        r.get("Id"): r.get("Target")
        for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels")).findall(f"{RELNS}Relationship")
    }
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    out: dict[str, str] = {}
    for s in wb.findall(f".//{NS}sheet"):
        target = rels[s.get(f"{RNS}id")]
        if not target.startswith("xl/"):
            target = "xl/" + target.lstrip("/")
        out[s.get("name")] = target
    return out


def read_sheet(z: zipfile.ZipFile, path: str, strings: list[str]) -> list[list[str]]:
    root = ET.fromstring(z.read(path))
    rows: list[list[str]] = []
    for row in root.findall(f".//{NS}row"):
        cells: list[str] = []
        for c in row.findall(f"{NS}c"):
            ref = c.get("r") or ""
            col_letters = "".join(ch for ch in ref if ch.isalpha())
            idx = col_to_idx(col_letters) if col_letters else len(cells)
            while len(cells) <= idx:
                cells.append("")
            t = c.get("t")
            v = c.find(f"{NS}v")
            if t == "s" and v is not None:
                cells[idx] = strings[int(v.text)]
            elif t == "inlineStr":
                is_el = c.find(f"{NS}is")
                if is_el is not None:
                    cells[idx] = "".join((tt.text or "") for tt in is_el.findall(f".//{NS}t"))
            elif v is not None:
                cells[idx] = v.text or ""
        rows.append(cells)
    return rows


def clean_name(s: str) -> str:
    """Collapse all whitespace (incl. embedded newlines for multi-line names)."""
    return re.sub(r"\s+", "", (s or "")).strip()


def find_header_row(rows: list[list[str]]) -> int | None:
    for i, r in enumerate(rows[:8]):
        if r and clean_name(r[0]) == "学校名称":
            return i
    return None


def parse_rate(raw: str) -> str:
    """Convert the Excel float (e.g. "0.479274611398964") to "XX.XX%"."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        f = float(raw)
    except ValueError:
        return raw
    return f"{f * 100:.2f}%"


def parse_sheet(rows: list[list[str]], district: str, now_iso: str) -> list[dict]:
    header_idx = find_header_row(rows)
    if header_idx is None:
        print(f"[parse_enrollment] {district}: no '学校名称' header row found, skipping",
              file=sys.stderr)
        return []

    out: list[dict] = []
    skipped_non_public = 0
    skipped_malformed = 0

    for r in rows[header_idx + 1:]:
        if len(r) < 5:
            r = r + [""] * (5 - len(r))
        name = clean_name(r[0])
        kind = clean_name(r[1])
        planned_raw = (r[2] or "").strip()
        registered_raw = (r[3] or "").strip()
        rate_raw = (r[4] or "").strip()

        if not name:
            continue
        if kind != "公办":
            skipped_non_public += 1
            continue
        try:
            planned = int(planned_raw)
        except ValueError:
            skipped_malformed += 1
            continue

        not_full = registered_raw == "未报满"
        if not_full:
            registered = planned
            rate_text = "100.00%"
        else:
            try:
                registered = int(registered_raw)
            except ValueError:
                skipped_malformed += 1
                continue
            rate_text = parse_rate(rate_raw)

        out.append({
            "name": name,
            "type": "公办",
            "planned": planned,
            "registered": registered,
            "notFull": not_full,
            "rateText": rate_text,
            "lastUpdated": now_iso,
        })

    if skipped_non_public or skipped_malformed:
        print(
            f"[parse_enrollment] {district}: emitted {len(out)} 公办 rows "
            f"(skipped {skipped_non_public} non-公办, {skipped_malformed} malformed)",
            file=sys.stderr,
        )
    return out


def sort_rows(rows: list[dict]) -> list[dict]:
    """Hottest first: lower rateText % → smaller chance → comes first."""
    def key(row: dict) -> tuple:
        try:
            v = float(row["rateText"].rstrip("%"))
        except (ValueError, AttributeError):
            v = 1e9
        return (v, row["name"])
    return sorted(rows, key=key)


def main() -> int:
    xlsx_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_XLSX
    if not xlsx_path.exists():
        raise SystemExit(f"missing source xlsx: {xlsx_path}")

    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    now_iso = dt.datetime.now().astimezone().isoformat(timespec="seconds")

    z = zipfile.ZipFile(xlsx_path)
    strings = load_strings(z)
    sheets = sheet_paths(z)

    total_rows = 0
    written = 0
    for sheet_name, path in sheets.items():
        district = SHEET_DISTRICT_OVERRIDE.get(sheet_name, sheet_name)
        rows = read_sheet(z, path, strings)
        snap_rows = sort_rows(parse_sheet(rows, district, now_iso))
        if not snap_rows:
            continue
        out_path = SNAPSHOT_DIR / f"{district}.json"
        out_path.write_text(
            json.dumps(
                {"district": district, "rows": snap_rows},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        total_rows += len(snap_rows)
        written += 1
        print(f"[parse_enrollment] {district}: {len(snap_rows)} rows → {out_path.relative_to(ROOT)}")

    print(f"[parse_enrollment] wrote {written} snapshot files, {total_rows} total rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
