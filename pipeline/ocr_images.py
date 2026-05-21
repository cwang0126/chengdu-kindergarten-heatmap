#!/usr/bin/env python3
"""OCR per-district kindergarten lottery screenshots → structured row tuples.

Replaces the previous "agent stares at images" workflow. Uses RapidOCR (ONNX,
no GPU) to extract text + boxes, clusters into table rows/columns, validates
each row, and splits into:

  data/ocr/<district>.py         clean rows (ready to consume by build_snapshots.py)
  data/ocr_review/<district>.json    flagged rows for LLM/human review

Source images live in `data/source/<YYYYMMDD>_<HHMM>_<district>.png`.

Usage
-----
    .venv/bin/python pipeline/ocr_images.py                  # all districts, latest stamp
    .venv/bin/python pipeline/ocr_images.py --district 双流区
    .venv/bin/python pipeline/ocr_images.py --stamp 20260521_1400 --district 高新区
    .venv/bin/python pipeline/ocr_images.py --district 双流区 --debug   # dump aligned table txt

Validation rules (mirrors .cursor/skills/kindergarten-ocr/SKILL.md)
------------------------------------------------------------------
  * skip header row + any row whose "办学类型" column != 公办 (we only want public)
  * planned is int; registered is int OR the literal "未报满"
  * rateText is "NN.NN%"
  * if registered != 未报满: registered >= planned, planned/registered ≈ rate ±0.51%
  * name must (a) be present in data/master.json OR (b) be a recognisable campus
    variant of a master entry (substring after stripping campus suffix in
    parentheses) — otherwise flagged.

Anything that fails validation goes into the review JSON with `reason`,
`raw_cells`, `confidences`, and a `candidates` list (top-3 master-roster names
by edit-distance) so the agent / human can resolve it without re-OCRing.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIR = ROOT / "data" / "source"
MASTER_PATH = ROOT / "data" / "master.json"
OCR_OUT_DIR = ROOT / "data" / "ocr"
REVIEW_DIR = ROOT / "data" / "ocr_review"
DEBUG_DIR = ROOT / "data" / "ocr_debug"
OVERRIDES_DIR = ROOT / "data" / "ocr_overrides"   # manual corrections, survive re-runs

# Column anchors are auto-detected per image by locating the header row text:
#   学校名称 | 办学类型 | 计划人数 | 当前报名人数 | 摇中概率
# Fallback (used when the header row can't be found) — derived from sample
# images, image width = 1080.
HEADER_TEXTS = {
    "name": ["学校名称"],
    "type": ["办学类型"],
    "planned": ["计划人数"],
    "registered": ["当前报名人数"],
    "rate": ["摇中概率", "摇中率", "中概率"],
}
DEFAULT_COL_ANCHORS = {
    "name": 220, "type": 495, "planned": 650, "registered": 820, "rate": 990,
}
COL_TOLERANCE = 110          # px; widest gap is ~140 between name and type
ROW_Y_TOLERANCE = 18         # px; row heights are ~45 so this groups single rows
MIN_CONFIDENCE = 0.55        # below this → flag the row

# Detector accuracy degrades sharply on images taller than ~1500 px. Slice tall
# images into horizontal chunks with overlap so each row appears intact in at
# least one chunk; boxes are re-projected to original image coords and deduped.
CHUNK_HEIGHT = 1200
CHUNK_OVERLAP = 150
CHUNK_THRESHOLD = 1500       # only chunk if image is taller than this

NUMERIC_RE = re.compile(r"^\d+$")
RATE_RE = re.compile(r"^\d{1,3}(?:\.\d{1,2})?%$")
NOT_FULL_TOKENS = {"未报满", "未报", "未满", "未报浦", "未报溝", "未报网"}  # OCR variants seen

PUBLIC_TOKENS = {"公办"}
NON_PUBLIC_TOKENS = {"普惠性民办", "其他民办", "民办", "普惠民办", "公益民办"}

# Common OCR letter↔digit confusions. We only apply these inside numeric cells
# (planned, registered, rate) where the cell SHOULD be a digit run.
DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "Q": "0", "C": "0",
                            "l": "1", "I": "1", "L": "1",
                            "S": "5", "B": "8", "t": "7"})

# Garbage tokens we should drop from cells entirely.
ROW_PREFIX_NOISE = re.compile(r"^[Oo○●◯\s]+")
ROW_SUFFIX_NOISE = re.compile(r"[Oo○●◯\s]+$")

# Title/subtitle rows above the table.
TITLE_PATTERNS = [
    re.compile(r"^\d{4}年.*报名人数统计"),
    re.compile(r"^统计时间[:：]"),
]


@dataclass
class RawCell:
    text: str
    confidence: float
    cx: float
    cy: float


@dataclass
class TableRow:
    y: float
    cells_by_col: dict = field(default_factory=lambda: defaultdict(list))

    def text(self, col: str) -> str:
        # Dedupe identical fragments (caused by chunk-overlap duplicates that
        # land in the same row but were treated as different boxes).
        cells = sorted(self.cells_by_col.get(col, []), key=lambda c: c.cx)
        out: list[str] = []
        seen: set[str] = set()
        for c in cells:
            if c.text in seen:
                continue
            seen.add(c.text)
            out.append(c.text)
        # For the name column: a parenthesized fragment is always a campus
        # suffix and should come last, even if its box's cx sorts before the
        # main name (e.g. when the wrapped 2nd line is shorter and centered).
        if col == "name" and len(out) > 1:
            parens = [s for s in out if s.startswith("(") or s.startswith("（")]
            rest = [s for s in out if s not in parens]
            out = rest + parens
        return "".join(out).strip()

    def conf(self, col: str) -> float:
        cells = self.cells_by_col.get(col, [])
        return min((c.confidence for c in cells), default=1.0)


@dataclass
class ParsedRow:
    name: str
    type_: str
    planned_text: str
    registered_text: str
    rate_text: str
    confidences: dict
    y: float

    # validation result
    valid: bool = False
    reason: Optional[str] = None
    warnings: List[str] = field(default_factory=list)  # info-only, doesn't block
    planned: Optional[int] = None
    registered: Optional[int] = None  # None means 未报满
    candidates: List[str] = field(default_factory=list)


# ---------- OCR + table layout ----------

_ocr_singleton = None


def get_ocr():
    global _ocr_singleton
    if _ocr_singleton is None:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_singleton = RapidOCR()
    return _ocr_singleton


def _ocr_one(image_path_or_array) -> list:
    ocr = get_ocr()
    result, _elapse = ocr(image_path_or_array)
    return result or []


def run_ocr(image_path: Path) -> List[RawCell]:
    """Run OCR on the image. Tall images are chunked with overlap; box Y-coords
    are re-projected back to the original image; duplicate boxes within the
    overlap region are deduped by (col, y_center)."""
    import numpy as np
    from PIL import Image as PILImage

    img = np.array(PILImage.open(image_path).convert("RGB"))
    h = img.shape[0]

    raw_boxes: list[tuple[list, str, float]] = []
    if h <= CHUNK_THRESHOLD:
        raw_boxes = list(_ocr_one(str(image_path)))
    else:
        y = 0
        while y < h:
            y_end = min(y + CHUNK_HEIGHT, h)
            chunk = img[y:y_end]
            for box, text, conf in _ocr_one(chunk):
                projected = [[float(p[0]), float(p[1]) + y] for p in box]
                raw_boxes.append((projected, text, conf))
            if y_end >= h:
                break
            y += CHUNK_HEIGHT - CHUNK_OVERLAP

    # Dedupe: when chunks overlap, the same OCR cell appears in two chunks with
    # slightly different y values and sometimes slightly different OCR text
    # (e.g. "未报满" vs "未报网"). Bucket by (cx-bucket, y-bucket) and keep the
    # highest-confidence box. Rows are ~45 px tall so y-bucket=20 fuses
    # duplicates without merging neighbours; cx-bucket=20 keeps text fragments
    # in the same horizontal slot from collapsing.
    bucket: dict[tuple[int, int], tuple[list, str, float]] = {}
    for box, text, conf in raw_boxes:
        text = (text or "").strip()
        if not text:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        cy = (min(ys) + max(ys)) / 2
        key = (int(round(cx / 20)), int(round(cy / 20)))
        prev = bucket.get(key)
        if prev is None or conf > prev[2]:
            bucket[key] = (box, text, float(conf))

    cells: List[RawCell] = []
    for box, text, conf in bucket.values():
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cells.append(RawCell(
            text=text,
            confidence=conf,
            cx=(min(xs) + max(xs)) / 2,
            cy=(min(ys) + max(ys)) / 2,
        ))
    return cells


def detect_column_anchors(cells: List[RawCell]) -> dict[str, float]:
    """Find header-row text boxes and use their X-centers as column anchors."""
    anchors: dict[str, float] = {}
    # Header row is in the top ~120 px; find it
    top_cells = [c for c in cells if c.cy < 120]
    for col, header_variants in HEADER_TEXTS.items():
        match = next((c for c in top_cells if c.text in header_variants), None)
        if match:
            anchors[col] = match.cx
    # Fill any missing anchors from defaults; bail if we found none at all
    if not anchors:
        return dict(DEFAULT_COL_ANCHORS)
    for col, default_x in DEFAULT_COL_ANCHORS.items():
        anchors.setdefault(col, default_x)
    return anchors


def column_ranges(anchors: dict[str, float]) -> dict[str, tuple[float, float]]:
    """Build per-column X-range using midpoints between consecutive anchors.
    The name column extends from x=0 to its right midpoint to handle long names
    whose centers shift leftward."""
    cols = ["name", "type", "planned", "registered", "rate"]
    ranges: dict[str, tuple[float, float]] = {}
    for i, c in enumerate(cols):
        left = 0.0 if i == 0 else (anchors[cols[i - 1]] + anchors[c]) / 2
        right = anchors[c] + 200 if i == len(cols) - 1 else (anchors[c] + anchors[cols[i + 1]]) / 2
        ranges[c] = (left, right)
    return ranges


def assign_to_column(cx: float, ranges: dict[str, tuple[float, float]]) -> Optional[str]:
    for col, (lo, hi) in ranges.items():
        if lo <= cx <= hi:
            return col
    return None


def cluster_into_rows(cells: List[RawCell]) -> List[TableRow]:
    anchors = detect_column_anchors(cells)
    ranges = column_ranges(anchors)
    in_columns = []
    for c in cells:
        col = assign_to_column(c.cx, ranges)
        if col is None:
            continue
        in_columns.append((c, col))
    in_columns.sort(key=lambda x: x[0].cy)

    rows: List[TableRow] = []
    for cell, col in in_columns:
        if rows and abs(cell.cy - rows[-1].y) <= ROW_Y_TOLERANCE:
            row = rows[-1]
            row.y = (row.y + cell.cy) / 2
        else:
            row = TableRow(y=cell.cy)
            rows.append(row)
        row.cells_by_col[col].append(cell)

    return merge_wrapped_names(rows)


def merge_wrapped_names(rows: List[TableRow]) -> List[TableRow]:
    """When a long school name wraps to two visual lines in the table cell,
    RapidOCR returns the second fragment as its own box, which we then cluster
    as a separate "orphan" row whose only populated column is `name` and whose
    text starts with `(`. Glue these into the previous row.

    The orphan fragment's cx may sort *before* the parent name (e.g. because
    the orphan is short and centered while the parent is long and spans across
    the cell), so we offset the orphan's cx to push it to the end of the
    combined name when joined."""
    if not rows:
        return rows
    merged: List[TableRow] = [rows[0]]
    for r in rows[1:]:
        only_name = (
            r.text("name")
            and not r.text("type")
            and not r.text("planned")
            and not r.text("registered")
            and not r.text("rate")
        )
        name_text = r.text("name")
        looks_like_fragment = name_text.startswith("(") or name_text.startswith("（")
        if only_name and looks_like_fragment and merged:
            # Find the rightmost cx in the parent row's name column so we can
            # place the orphan beyond it; cy ordering remains stable.
            parent_cells = merged[-1].cells_by_col.get("name", [])
            max_cx = max((c.cx for c in parent_cells), default=0)
            for c in r.cells_by_col.get("name", []):
                c.cx = max_cx + 100 + c.cx
                merged[-1].cells_by_col["name"].append(c)
            continue
        merged.append(r)
    return merged


# ---------- Parsing + validation ----------

def looks_like_header(row: TableRow) -> bool:
    """Header row text in the screenshot is literally `学校名称`. We must not
    drop data rows whose school name happens to contain `学校` (e.g.
    `简阳市XX学校附设幼儿班`)."""
    return row.text("name") in ("学校名称", "名称")


def looks_like_title(row: TableRow) -> bool:
    """Title/subtitle rows above the table data: 2026年成都市..., 统计时间:..."""
    combined = "".join(row.text(c) for c in ("name", "type", "planned", "registered", "rate"))
    return any(p.search(combined) for p in TITLE_PATTERNS)


def clean_numeric_cell(s: str) -> str:
    """Strip leading/trailing OCR-noise (like 'O' from zebra-row bullets) and
    apply letter→digit substitutions inside a cell expected to be a number."""
    if not s:
        return s
    s = ROW_PREFIX_NOISE.sub("", s)
    s = ROW_SUFFIX_NOISE.sub("", s)
    s = s.translate(DIGIT_FIX)
    return s


def clean_type_cell(s: str) -> str:
    """Type column should be exactly 公办 or 普惠性民办 / 其他民办. OCR sometimes
    glues fragments from adjacent boxes ("公分公办", "中7公办", "O公办"). Pick the
    longest known-type substring."""
    if not s:
        return s
    for tok in ["普惠性民办", "其他民办", "公办", "民办"]:
        if tok in s:
            return tok
    return s


def clean_registered_cell(s: str) -> str:
    """Registered column is either an int or '未报满'."""
    if not s:
        return s
    # Strip noisy prefix/suffix
    cleaned = ROW_PREFIX_NOISE.sub("", s)
    cleaned = ROW_SUFFIX_NOISE.sub("", cleaned)
    # If it contains a 未报满-variant token, just normalize to that
    for tok in ["未报满", "未报网", "未报浦", "未报溝", "未满", "未报"]:
        if tok in cleaned:
            return "未报满"
    return cleaned.translate(DIGIT_FIX)


def clean_rate_cell(s: str) -> str:
    """Rate column should be NN.NN%. Sometimes the OCR concatenates duplicates
    ('100.00%100.0070') — take just the first percent-terminated token."""
    if not s:
        return s
    m = re.search(r"\d{1,3}(?:\.\d{1,2})?%", s)
    return m.group(0) if m else s


def parse_row(row: TableRow) -> Optional[ParsedRow]:
    name = normalize_paren(row.text("name"))
    type_t = clean_type_cell(row.text("type"))
    planned_t = clean_numeric_cell(row.text("planned"))
    registered_t = clean_registered_cell(row.text("registered"))
    rate_t = clean_rate_cell(row.text("rate"))

    if not any([name, type_t, planned_t, registered_t, rate_t]):
        return None

    return ParsedRow(
        name=name,
        type_=type_t,
        planned_text=planned_t,
        registered_text=registered_t,
        rate_text=rate_t,
        confidences={
            "name": row.conf("name"),
            "type": row.conf("type"),
            "planned": row.conf("planned"),
            "registered": row.conf("registered"),
            "rate": row.conf("rate"),
        },
        y=row.y,
    )


def normalize_paren(name: str) -> str:
    """Project convention: ASCII parens, no space before '(' or after ')'."""
    s = name.replace("（", "(").replace("）", ")")
    s = re.sub(r"\s+\(", "(", s)
    s = re.sub(r"\)\s+", ") ", s)  # keep at most one space after ) (mid-name)
    return s.strip()


def name_variants(name: str) -> list[str]:
    """Variants to try when matching against master roster. Handles the case
    where the screenshot drops the "成都市" prefix (e.g. 龙泉驿区's table)."""
    cands = {name}
    n = normalize_paren(name).strip()
    cands.add(n)
    # Strip campus suffix in parens
    base = re.sub(r"\([^)]*\)", "", n).strip()
    if base:
        cands.add(base)
    # If name starts with a district keyword (区/市/县/新区) without 成都市 prefix,
    # try adding 成都市 prefix.
    if n and not n.startswith("成都"):
        cands.add("成都市" + n)
        if base and not base.startswith("成都"):
            cands.add("成都市" + base)
    return list(cands)


def name_candidates(name: str, master_names: list[str], k: int = 3) -> List[str]:
    base = re.sub(r"\([^)]*\)", "", normalize_paren(name)).strip()
    cands = difflib.get_close_matches(name, master_names, n=k, cutoff=0.6)
    if base and base != name:
        cands += [m for m in difflib.get_close_matches(base, master_names, n=k, cutoff=0.6) if m not in cands]
    return cands[:k]


def validate(p: ParsedRow, master_names_for_district: set[str], all_master_names: list[str]) -> ParsedRow:
    """Validate a parsed row. Low-confidence-only flagging is intentionally
    omitted: the math + name-in-master checks below catch real OCR errors,
    while genuine OCR misreads on a single cell often produce valid-looking
    text. We rely on math-mismatch as the strongest signal."""
    issues = []

    # Type column must be 公办
    if not p.type_:
        issues.append("type_empty")
    elif p.type_ in PUBLIC_TOKENS:
        pass
    elif p.type_ in NON_PUBLIC_TOKENS or "民办" in p.type_:
        # Not public; not an error, just signal skip
        p.valid = False
        p.reason = "skip_non_public"
        return p
    else:
        issues.append(f"type_unknown({p.type_!r})")

    # Planned: must be integer
    if not NUMERIC_RE.match(p.planned_text):
        issues.append(f"planned_not_int({p.planned_text!r})")
    else:
        p.planned = int(p.planned_text)

    # Registered: integer OR not-full token
    if p.registered_text in NOT_FULL_TOKENS:
        p.registered = None
    elif NUMERIC_RE.match(p.registered_text):
        p.registered = int(p.registered_text)
    else:
        issues.append(f"registered_unparseable({p.registered_text!r})")

    # Rate: must look like NN.NN% or NN%
    rate_norm = p.rate_text.replace(" ", "")
    if not RATE_RE.match(rate_norm):
        issues.append(f"rate_unparseable({p.rate_text!r})")
    p.rate_text = rate_norm

    # Cross-field math
    if p.planned is not None and p.registered is not None:
        if p.registered < p.planned:
            issues.append(f"registered<{p.planned} ({p.registered})")
        elif rate_norm.endswith("%"):
            try:
                stated = float(rate_norm.rstrip("%"))
                computed = p.planned / p.registered * 100
                if abs(stated - computed) > 0.51:
                    issues.append(f"rate_mismatch(stated={stated:.2f}% computed={computed:.2f}%)")
            except ValueError:
                pass

    # Name presence in master.
    #
    # Project convention is "trust the screenshot": if the row name maps to a
    # known master entry only via 成都市-prefix insertion (e.g. the 龙泉驿区
    # screenshot prints "龙泉驿区X" while master has "成都市龙泉驿区X"), we
    # accept the match but KEEP the row's screenshot spelling. We only rewrite
    # p.name when an exact/paren-normalized variant of the row name itself is
    # in the roster.
    if p.name:
        all_set = set(all_master_names)
        district_set = master_names_for_district
        row_norm = normalize_paren(p.name).strip()

        matched_canon: Optional[str] = None
        for v in (row_norm, p.name):
            if v in district_set or v in all_set:
                matched_canon = v
                break

        is_known = matched_canon is not None
        if not is_known and row_norm and not row_norm.startswith("成都"):
            prefixed = "成都市" + row_norm
            if prefixed in district_set or prefixed in all_set:
                is_known = True

        if not is_known:
            # Campus-variant detection: strip the parenthesized suffix and
            # trailing 园区/分园/校区 phrase and see if the resulting base name
            # is a known school. Also try "master name is a prefix of p.name"
            # for un-parenthesized suffixes like "X幼儿园卫星园区".
            base = re.sub(r"\([^)]*\)", "", row_norm).strip()
            base = re.sub(r"[\u4e00-\u9fa5A-Za-z0-9]{1,6}(?:园区|分园|校区)$", "", base)
            base_variants = {base}
            if base and not base.startswith("成都"):
                base_variants.add("成都市" + base)
            if any(v in district_set or v in all_set for v in base_variants if v):
                is_known = True
            else:
                roster_prefix = next(
                    (m for m in district_set
                     if len(m) >= 8 and row_norm.startswith(m) and row_norm != m),
                    None,
                )
                if roster_prefix is None:
                    pn_base = re.sub(r"\([^)]*\)", "", row_norm).strip()
                    roster_prefix = next(
                        (m for m in all_master_names
                         if len(m) >= 8 and pn_base.startswith(m) and pn_base != m),
                        None,
                    )
                is_known = roster_prefix is not None

        if not is_known:
            p.candidates = name_candidates(row_norm, all_master_names)
            # name_not_in_master is a WARNING (still ships to snapshot —
            # geocoder will resolve as a snapshot-only name). It surfaces in
            # the review file so the agent can decide whether to add an
            # override mapping it to the canonical master entry.
            p.warnings.append("name_not_in_master")
        elif matched_canon is not None:
            p.name = matched_canon

    if issues:
        p.valid = False
        p.reason = "; ".join(issues)
    else:
        p.valid = True
    return p


# ---------- Output ----------

def to_row_tuple(p: ParsedRow):
    """Convert a validated ParsedRow to the tuple format consumed by build_snapshots.py."""
    if p.registered is None:
        return (p.name, p.planned)
    return (p.name, p.planned, p.registered, p.rate_text)


def write_clean_module(district: str, rows: List[ParsedRow]):
    OCR_OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OCR_OUT_DIR / f"{district}.py"
    lines = [
        "# -*- coding: utf-8 -*-",
        f"# Auto-generated by pipeline/ocr_images.py for {district}.",
        "# Do not hand-edit this file directly; edits should happen via the review tool",
        "# (data/ocr_review/<district>.json) and then this file is regenerated.",
        "ROWS = [",
    ]
    for p in rows:
        t = to_row_tuple(p)
        if len(t) == 2:
            lines.append(f"    ({t[0]!r}, {t[1]}),")
        else:
            lines.append(f"    ({t[0]!r}, {t[1]}, {t[2]}, {t[3]!r}),")
    lines.append("]")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_review(district: str, flagged: List[ParsedRow], warnings: List[ParsedRow], skipped_non_public: int):
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    path = REVIEW_DIR / f"{district}.json"
    def serialize(p: ParsedRow) -> dict:
        return {
            "reason": p.reason,
            "warnings": p.warnings,
            "name": p.name,
            "type": p.type_,
            "planned_text": p.planned_text,
            "registered_text": p.registered_text,
            "rate_text": p.rate_text,
            "confidences": {k: round(v, 3) for k, v in p.confidences.items()},
            "candidates": p.candidates,
            "image_y": round(p.y, 1),
        }
    payload = {
        "district": district,
        "flagged_count": len(flagged),
        "warning_count": len(warnings),
        "skipped_non_public_count": skipped_non_public,
        "flagged": [serialize(p) for p in flagged],
        "warnings": [serialize(p) for p in warnings],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def write_debug(district: str, raw_cells: List[RawCell], rows: List[TableRow]):
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    path = DEBUG_DIR / f"{district}.txt"
    out = []
    out.append(f"# {district}: {len(raw_cells)} raw cells, {len(rows)} table rows")
    out.append("")
    out.append(f"{'y':>6}  {'name':<40}  {'type':<8}  {'planned':>7}  {'reg':>10}  {'rate':>8}")
    for r in rows:
        out.append(
            f"{r.y:>6.0f}  "
            f"{r.text('name')[:40]:<40}  "
            f"{r.text('type'):<8}  "
            f"{r.text('planned'):>7}  "
            f"{r.text('registered'):>10}  "
            f"{r.text('rate'):>8}"
        )
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path


# ---------- Driver ----------

def load_master() -> tuple[dict[str, set[str]], list[str]]:
    if not MASTER_PATH.exists():
        return {}, []
    data = json.loads(MASTER_PATH.read_text(encoding="utf-8"))
    by_district: dict[str, set[str]] = defaultdict(set)
    all_names: list[str] = []
    for s in data.get("schools", []):
        by_district[s["district"]].add(s["name"])
        all_names.append(s["name"])
    return by_district, all_names


def find_image(district: str, stamp: Optional[str]) -> Optional[Path]:
    pattern = f"{stamp}_{district}.png" if stamp else f"*_{district}.png"
    matches = sorted(SOURCE_DIR.glob(pattern))
    if not matches:
        return None
    return matches[-1]


def load_overrides(district: str) -> list[dict]:
    """Optional `data/ocr_overrides/<district>.json` with manual corrections.

    Format:
      [
        {"match": {"name": "...", "planned": 60}, "set": {"registered": 84}},
        ...
      ]
    `match` keys are AND-ed; supports "name" (exact) and/or "planned" (int).
    `set` keys: name, planned, registered (int or "未报满"), rate_text, type.
    """
    path = OVERRIDES_DIR / f"{district}.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def apply_override(p: ParsedRow, overrides: list[dict]) -> bool:
    """Mutate p in place if any override matches; returns True if matched.

    Matching happens BEFORE numeric parsing / name canonicalization, so the
    row's name may include a campus suffix the master roster doesn't have, OR
    drop the "成都市" prefix that master DOES have. We match by checking whether
    either side's name_variants overlap (`""` interpreted as "any")."""
    for ov in overrides:
        m = ov.get("match", {})
        if "name" in m:
            ov_variants = set(name_variants(m["name"]))
            row_variants = set(name_variants(p.name))
            if ov_variants.isdisjoint(row_variants):
                continue
        if "planned" in m and str(m["planned"]) != p.planned_text:
            continue
        s = ov.get("set", {})
        if "name" in s:
            p.name = s["name"]
        if "planned" in s:
            p.planned_text = str(s["planned"])
        if "registered" in s:
            p.registered_text = "未报满" if s["registered"] == "未报满" else str(s["registered"])
        if "rate_text" in s:
            p.rate_text = s["rate_text"]
        if "type" in s:
            p.type_ = s["type"]
        return True
    return False


def process_district(district: str, stamp: Optional[str], debug: bool, master) -> dict:
    by_district, all_names = master
    image = find_image(district, stamp)
    if image is None:
        return {"district": district, "error": f"no image found (stamp={stamp})"}

    cells = run_ocr(image)
    table_rows = cluster_into_rows(cells)

    if debug:
        write_debug(district, cells, table_rows)

    overrides = load_overrides(district)
    overrides_applied = 0

    clean: List[ParsedRow] = []
    flagged: List[ParsedRow] = []
    name_warnings: List[ParsedRow] = []
    skipped_non_public = 0

    for tr in table_rows:
        if looks_like_header(tr) or looks_like_title(tr):
            continue
        p = parse_row(tr)
        if p is None:
            continue
        if apply_override(p, overrides):
            overrides_applied += 1
        p = validate(p, by_district.get(district, set()), all_names)
        if p.reason == "skip_non_public":
            skipped_non_public += 1
            continue
        if p.valid:
            clean.append(p)
            if p.warnings:
                name_warnings.append(p)
        else:
            flagged.append(p)

    # Sort clean rows by ascending rate (matches snapshot ordering)
    def _rate(p):
        try:
            return float(p.rate_text.rstrip("%"))
        except Exception:
            return 999.0
    clean.sort(key=lambda p: (_rate(p), p.name))

    clean_path = write_clean_module(district, clean)
    review_path = write_review(district, flagged, name_warnings, skipped_non_public)
    return {
        "district": district,
        "image": str(image.relative_to(ROOT)),
        "clean_rows": len(clean),
        "warning_rows": len(name_warnings),
        "flagged_rows": len(flagged),
        "skipped_non_public": skipped_non_public,
        "overrides_applied": overrides_applied,
        "clean_file": str(clean_path.relative_to(ROOT)),
        "review_file": str(review_path.relative_to(ROOT)),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--district", action="append", default=[],
                    help="Process only this district (repeatable). Default: all.")
    ap.add_argument("--stamp", default=None,
                    help="Image timestamp prefix, e.g. 20260521_1400. Default: latest match.")
    ap.add_argument("--debug", action="store_true",
                    help="Also write data/ocr_debug/<district>.txt with the aligned table.")
    args = ap.parse_args()

    master = load_master()

    if args.district:
        targets = args.district
    else:
        seen = set()
        targets = []
        for p in sorted(SOURCE_DIR.glob("*_*.png")):
            d = p.stem.split("_", 2)[-1] if "_" in p.stem else p.stem
            if d not in seen:
                seen.add(d)
                targets.append(d)

    summary = []
    for d in targets:
        print(f"[ocr] {d} ...", file=sys.stderr, flush=True)
        r = process_district(d, args.stamp, args.debug, master)
        summary.append(r)
        if "error" in r:
            print(f"  ERROR: {r['error']}", file=sys.stderr)
        else:
            ov = f"  overrides={r['overrides_applied']:>2}" if r.get("overrides_applied") else ""
            print(
                f"  clean={r['clean_rows']:>3}  name-warn={r['warning_rows']:>3}  "
                f"flagged={r['flagged_rows']:>3}  non-public-skipped={r['skipped_non_public']:>3}{ov}"
            )

    print("\n=== summary ===")
    total_clean = sum(r.get("clean_rows", 0) for r in summary)
    total_warn = sum(r.get("warning_rows", 0) for r in summary)
    total_flagged = sum(r.get("flagged_rows", 0) for r in summary)
    print(f"districts processed : {len(summary)}")
    print(f"total clean rows    : {total_clean}")
    print(f"name-warning rows   : {total_warn}  (shipped, but name not in master roster — review)")
    print(f"total flagged rows  : {total_flagged}  (NOT shipped — see {REVIEW_DIR.relative_to(ROOT)}/)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
