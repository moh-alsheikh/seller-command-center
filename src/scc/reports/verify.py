"""Proving that every number in a report comes from the database. Two deterministic checks:

1. ``unsupported_numbers``: every number the AGENT wrote (title, summary, chart titles) must
   appear in the report's own data or key figures. ``create_report`` runs this before saving:
   a report with a made-up number is rejected, nothing is written, and the error lists the
   key figures so the agent can fix its text (remove the number, or quote a real one).
2. ``reproduce``: run each saved chart's data spec against the database again and compare it
   with the saved data. The evals run this on every report they produce: it proves the saved
   report shows what the database says, with nothing edited or invented on the way.

What counts as "a number the agent claims" (``extract_claims``)? Anything with a currency
sign, a % sign, a scale word (k, m, million, مليون, ...), a thousands separator or decimals,
plus any bare whole number above 31 that isn't a year. Left alone: years (2026), dates
(2026-11-13), small whole numbers (top 10, 12 months, 1-13 November) and numbers that are part
of a code (85123A). Arabic-Indic digits are read too.

A claim is supported when a value in the data rounds to it at the precision it was written
with: "£8.5m" is supported by 8,520,270.75 (within ±£50,000) and "84.6%" by 84.62. A
derived number the data doesn't contain ("£233k more than last year") is not supported.
This is deliberately strict: it's cheaper for the agent to drop a number than for the seller
to act on a wrong one.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import duckdb

from scc.reports.sources import fetch_dataset
from scc.tools._common import ToolInputError

# Arabic-Indic and Persian digits, Arabic decimal/thousands separators, the Arabic percent
# sign and the Unicode minus, all mapped to their ASCII equivalents.
_TRANSLATE = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬٪−", "01234567890123456789.,%-")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")
_SCALES = {
    "k": 1e3, "thousand": 1e3, "ألف": 1e3, "آلاف": 1e3,
    "m": 1e6, "million": 1e6, "مليون": 1e6, "ملايين": 1e6,
    "bn": 1e9, "billion": 1e9, "مليار": 1e9,
}  # fmt: skip
_NUMBER = re.compile(
    r"(?<![A-Za-z0-9_.,/\-–])"  # not inside a code, a bigger number or a range like 1-13
    r"(?P<cur>[£$€]\s?)?"
    r"(?P<sign>[+-])?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s?(?P<scale>" + "|".join(sorted(_SCALES, key=len, reverse=True)) + r"))?"
    r"(?P<pct>\s?%)?"
    r"(?![A-Za-z0-9_]|[.,]\d)",  # "8.5 more" is 8.5, not 8.5m; "8.5" is never just "8"
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Claim:
    text: str  # as written, e.g. "£8.5m"
    value: float  # 8_500_000.0 (always positive: the sign is a direction, checked by words)
    tolerance: float  # half a unit of the last digit written, e.g. 50_000.0
    percent: bool = False  # "12%" must match a percentage, not a revenue cell of 12


@dataclass
class KnownNumbers:
    """What the report contains, split so a percentage claim can't match an amount."""

    plain: list[float] = field(default_factory=list)
    percent: list[float] = field(default_factory=list)


def extract_claims(text: str) -> list[Claim]:
    """The numbers in ``text`` that state a figure (see the module docstring)."""
    clean = _ISO_DATE.sub(" ", (text or "").translate(_TRANSLATE))
    claims = []
    for m in _NUMBER.finditer(clean):
        digits = m["num"].replace(",", "")
        value = float(digits)
        scale = _SCALES[m["scale"].lower()] if m["scale"] else 1.0
        bare = not (m["cur"] or m["pct"] or m["scale"] or "," in m["num"] or "." in digits)
        if bare and (value <= 31 or 1900 <= value <= 2100):
            continue  # a day, a "top 10", a year: not a figure
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        tolerance = 0.5 * 10**-decimals * scale
        claims.append(Claim(m.group().strip(), value * scale, tolerance, bool(m["pct"])))
    return claims


# A column whose values are rates (from SQL charts): its cells can back a "%" claim, both as
# written (12.5) and as a fraction (0.125 -> 12.5%).
_RATE_COLUMN = re.compile(r"pct|percent|share|rate|ratio|%|نسبة|حصة", re.IGNORECASE)


def known_numbers(data: list[list[dict]], figures: list[tuple[float, bool]]) -> KnownNumbers:
    """Every number the report contains: the key figures ((value, is_percent) pairs), data
    cells, numbers inside text cells (the 22423 in "22423 REGENCY CAKESTAND") and row counts."""
    known = KnownNumbers()
    for value, is_percent in figures:
        (known.percent if is_percent else known.plain).append(abs(value))
    for rows in data:
        known.plain.append(float(len(rows)))
        for row in rows:
            for column, cell in row.items():
                if isinstance(cell, bool) or cell is None:
                    continue
                if isinstance(cell, int | float):
                    if math.isnan(cell):
                        continue
                    known.plain.append(abs(float(cell)))
                    if _RATE_COLUMN.search(str(column)):
                        known.percent += [abs(float(cell)), abs(float(cell)) * 100]
                elif isinstance(cell, str):
                    known.plain += [float(n) for n in re.findall(r"\d+(?:\.\d+)?", cell)]
    return known


def report_texts(spec: dict) -> list[tuple[str, str]]:
    """(where, text) for everything the agent wrote."""
    texts = [("title", str(spec.get("title") or "")), ("summary", str(spec.get("summary") or ""))]
    texts += [
        (f"chart {i} title", str(c.get("title") or ""))
        for i, c in enumerate(spec.get("charts") or [], 1)
    ]
    return texts


def unsupported_numbers(spec: dict, known: KnownNumbers) -> list[str]:
    """Each claimed number with no matching value in the report, e.g. "'£50m' (summary)"."""
    problems = []
    for where, text in report_texts(spec):
        for claim in extract_claims(text):
            pool = known.percent if claim.percent else known.plain
            if not any(abs(k - claim.value) <= claim.tolerance + 1e-9 for k in pool):
                problems.append(f"{claim.text!r} ({where})")
    return problems


# --------------------------------------------------------------------------------------------
# Reproduce a saved report from the database
# --------------------------------------------------------------------------------------------


def _normalise(rows: list[dict]) -> list[dict]:
    """Same JSON round trip as report.json, with NaN as None and floats to 6 decimals, so a
    fresh DataFrame and the saved rows compare equal when the numbers are the same."""

    def fix(v: Any) -> Any:
        if isinstance(v, float):
            return None if math.isnan(v) else round(v, 6)
        return v

    loaded = json.loads(json.dumps(rows, default=str))
    return [{k: fix(v) for k, v in row.items()} for row in loaded]


def reproduce(record: dict, con: duckdb.DuckDBPyConnection, as_of: date) -> list[str]:
    """Re-fetch every chart of a saved report (report.json). Empty list = identical."""
    problems = []
    charts = record.get("spec", {}).get("charts") or []
    saved_data = record.get("data") or []
    if len(charts) != len(saved_data):
        return [f"{len(charts)} charts but {len(saved_data)} saved datasets"]
    for i, (chart, saved) in enumerate(zip(charts, saved_data, strict=True), 1):
        try:
            fresh = fetch_dataset(con, as_of, chart.get("data") or {})
        except ToolInputError as err:
            problems.append(f"chart {i}: cannot re-run its data spec ({err})")
            continue
        if _normalise(fresh.df.to_dict(orient="records")) != _normalise(saved):
            problems.append(f"chart {i}: saved data differs from the database")
    return problems
