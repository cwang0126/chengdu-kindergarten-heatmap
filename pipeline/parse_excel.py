#!/usr/bin/env python3
"""Parse data/source/2026年成都幼儿园名单.xlsx → data/master.json.

The Excel is the authoritative roster of every kindergarten in Chengdu (23 sheets,
one per 区/市/县). Schema per row:

    序号 | 区（市）县 | 街道（乡镇） | 幼儿园名称 | 详细地址 | 办园性质 | 咨询电话

Output `data/master.json`:

{
  "version": 1,
  "sourceFile": "data/source/2026年成都幼儿园名单.xlsx",
  "updatedAt": "<ISO-8601>",
  "schools": [
    { "id": "<district>-<seq>", "name": "...", "district": "...",
      "street": "...", "address": "...", "nature": "公办园|普惠性民办园|其他民办园",
      "phone": "..." },
    ...
  ]
}

Implemented with stdlib only (xlsx is just a zip of XML).

Dirty data handled:
 - 简阳市 sheet: nature column sometimes contains address text — we detect and
   flag with nature='unknown' rather than letting bad data into the heatmap.
 - Nature spelling variants (普惠民办园, 普 惠性民 办 园, 其他 民办 园) are
   normalized to the canonical 3 values.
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
XLSX_PATH = ROOT / "data" / "source" / "2026年成都幼儿园名单.xlsx"
MASTER_PATH = ROOT / "data" / "master.json"

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
RELNS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

CANONICAL_NATURES = ("公办园", "普惠性民办园", "其他民办园")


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


def clean(s: str) -> str:
    return re.sub(r"\s+", "", (s or "").replace("\n", "")).strip()


def normalize_nature(raw: str) -> str:
    """Map the 'nature' column to one of the 3 canonical values, or 'unknown'."""
    n = re.sub(r"\s+", "", raw or "")
    if not n:
        return "unknown"
    # Common variants:
    if n in ("公办园", "公办"):
        return "公办园"
    if n in ("其他民办园", "其他民办", "民办园"):
        return "其他民办园"
    # Catch all 普惠* + 民办 variants
    if n.startswith("普惠") and "民办" in n:
        return "普惠性民办园"
    # Anything else (e.g. an address fragment leaking from a misaligned cell)
    return "unknown"


def parse() -> dict:
    if not XLSX_PATH.exists():
        raise SystemExit(f"missing source xlsx: {XLSX_PATH}")
    z = zipfile.ZipFile(XLSX_PATH)
    strings = load_strings(z)
    sheets = sheet_paths(z)

    schools: list[dict] = []
    unknown_natures = 0
    skipped_no_name = 0

    for district, path in sheets.items():
        rows = read_sheet(z, path, strings)
        # Data rows: cell[0] is a number (序号). Header rows have non-numeric cell[0].
        for r in rows:
            if len(r) < 6:
                continue
            seq_raw = (r[0] or "").strip()
            if not seq_raw.isdigit():
                continue
            name = clean(r[3])
            if not name:
                skipped_no_name += 1
                continue
            address = clean(r[4])
            nature = normalize_nature(r[5])
            if nature == "unknown":
                unknown_natures += 1
            phone = clean(r[6]) if len(r) > 6 else ""
            street = clean(r[2])

            schools.append({
                "id": f"{district}-{int(seq_raw):03d}",
                "name": name,
                "district": district,
                "street": street,
                "address": address,
                "nature": nature,
                "phone": phone,
            })

    print(
        f"[parse_excel] parsed {len(schools)} schools across {len(sheets)} districts; "
        f"unknown_nature={unknown_natures}, skipped_no_name={skipped_no_name}",
        file=sys.stderr,
    )
    return {
        "version": 1,
        "sourceFile": str(XLSX_PATH.relative_to(ROOT)),
        "updatedAt": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "schools": schools,
    }


def main() -> int:
    data = parse()
    MASTER_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[parse_excel] wrote {MASTER_PATH.relative_to(ROOT)} ({len(data['schools'])} schools)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
