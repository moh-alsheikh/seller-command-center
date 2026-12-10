"""Key figures for a report: the headline numbers, computed by code from each chart's data.

Why this exists (design rule 4, "metrics come from deterministic code"): the report designer
writes the title and summary in the same `create_report` call that fetches the data, so it
has not seen the chart numbers when it writes. Any figure it typed into the summary would be
unchecked. So the model writes no figures. This module reads each chart's Dataset and adds
the figures a seller looks for first: the total, the best and worst period, the latest
value, the change on last year, and the biggest slice.

Only figures that are TRUE for the data are produced:
- **Totals** only when the values can be added up. Revenue, units and orders per month add
  up; distinct customers per month do not (a customer who buys in two months would be
  counted twice). The curated sources know which is which (``Dataset.additive``). For SQL
  charts we can't know, so there is no total, except on a pie chart, which shows parts of a
  whole by definition.
- **Lowest** and **latest** only on a time axis. On a ranking, "lowest" is just the last
  row the agent chose to show.
- **Change on last year** only for ``revenue_trend`` with ``compare_previous_year``, whose
  previous-year window is the same days one year earlier (like for like).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any

import pandas as pd

from scc.reports.sources import Dataset

# Label templates, in the report's language. {col} is the measure, e.g. "net revenue".
LABELS = {
    "en": {
        "total": "Total {col}",
        "highest": "Highest {col}",
        "lowest": "Lowest {col}",
        "latest": "Latest {col}",
        "change": "Change on a year earlier",
        "share": "Largest share of {col}",
        "count": "Number of values",
        "median": "Median {col}",
        "average": "Average {col}",
        "vs": "vs",
    },
    "ar": {
        "total": "إجمالي {col}",
        "highest": "أعلى {col}",
        "lowest": "أدنى {col}",
        "latest": "آخر {col}",
        "change": "التغير عن العام السابق",
        "share": "أكبر حصة من {col}",
        "count": "عدد القيم",
        "median": "وسيط {col}",
        "average": "متوسط {col}",
        "vs": "مقابل",
    },
}

_ISO_PERIOD = re.compile(r"\d{4}-\d{2}(-\d{2})?")


@dataclass(frozen=True)
class KeyFigure:
    kind: str  # total | highest | lowest | latest | change | share | count | median | average
    column: str  # the measure the figure is about, e.g. "net_revenue" (a column of the data)
    value: float  # the number itself (a percentage for change and share)
    at: str = ""  # where it happened: a period ("2026-10") or a category ("Germany")
    against: str = ""  # for change: the column compared with, e.g. "2025"

    @property
    def percent(self) -> bool:
        return self.kind in ("change", "share")

    def label(self, lang: str = "en") -> str:
        words = LABELS.get(lang, LABELS["en"])
        return words[self.kind].format(col=self.column.replace("_", " "))

    def formatted(self) -> str:
        if self.kind == "change":
            return f"{self.value:+.1f}%"
        if self.kind == "share":
            return f"{self.value:.1f}%"
        return format_number(self.value)

    def where(self, lang: str = "en") -> str:
        if self.kind == "change":
            return f"{self.column} {LABELS.get(lang, LABELS['en'])['vs']} {self.against}"
        return self.at

    def text(self, lang: str = "en") -> str:
        """One line, e.g. "Highest net revenue: 1,408,116.91 (2026-10)"."""
        where = self.where(lang)
        return f"{self.label(lang)}: {self.formatted()}" + (f" ({where})" if where else "")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def format_number(value: float) -> str:
    """Thousands separators; whole numbers without decimals, others with two."""
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"


# --------------------------------------------------------------------------------------------
# Where: formatting the x value a figure belongs to
# --------------------------------------------------------------------------------------------


def _as_date(value: Any) -> date | None:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def is_time_axis(x: pd.Series) -> bool:
    """True when every x value is a date, or a string like 2026-10 / 2026-10-01."""
    values = x.dropna()
    if values.empty:
        return False
    return all(
        _as_date(v) is not None or (isinstance(v, str) and _ISO_PERIOD.fullmatch(v)) for v in values
    )


def _formatter(x: pd.Series):
    """How to print an x value. Monthly periods (every date on the 1st) print as 2026-10, so
    a month's total is not mistaken for a single day's."""
    dates = [_as_date(v) for v in x.dropna()]
    monthly = len(dates) >= 2 and all(d is not None and d.day == 1 for d in dates)

    def fmt(value: Any) -> str:
        d = _as_date(value)
        if d is not None:
            return d.strftime("%Y-%m") if monthly else d.isoformat()
        if isinstance(value, float):
            return format_number(value)
        return str(value)

    return fmt


# --------------------------------------------------------------------------------------------
# The figures
# --------------------------------------------------------------------------------------------


def key_figures(ds: Dataset, chart_type: str) -> list[KeyFigure]:
    """The headline figures for one chart. Empty when there is nothing safe to say."""
    df = ds.df
    if df.empty:
        return []
    if chart_type == "histogram" or not ds.y:
        return _distribution(ds)
    if ds.series:
        return _long_format(ds)

    fmt = _formatter(df[ds.x])
    time_axis = is_time_axis(df[ds.x])
    with_totals = ds.additive or chart_type == "pie"
    figures: list[KeyFigure] = []

    if ds.compare and len(ds.y) == 2:
        current, previous = ds.y
        if ds.additive:
            figures += _change(df, current, previous)
        columns = [current]  # the previous year's highs and lows would only add noise
    else:
        columns = ds.y

    for col in columns:
        rows = df[df[col].notna()]
        if rows.empty:
            continue
        values = pd.to_numeric(rows[col])
        if with_totals and not (ds.compare and ds.additive):  # _change already gave totals
            figures.append(KeyFigure("total", col, float(values.sum())))
        top = rows.loc[values.idxmax()]
        figures.append(KeyFigure("highest", col, float(top[col]), fmt(top[ds.x])))
        if time_axis and len(rows) > 1:
            low = rows.loc[values.idxmin()]
            figures.append(KeyFigure("lowest", col, float(low[col]), fmt(low[ds.x])))
            last = rows.sort_values(ds.x).iloc[-1]
            figures.append(KeyFigure("latest", col, float(last[col]), fmt(last[ds.x])))

    if chart_type == "pie" and len(ds.y) == 1:
        figures += _largest_share(df, ds.x, ds.y[0], fmt)
    return figures


def _change(df: pd.DataFrame, current: str, previous: str) -> list[KeyFigure]:
    """Totals of both periods and the % change. Months with no previous-year data (the first
    year of the data) are left out of BOTH totals, so the comparison stays like for like."""
    both = df[df[current].notna() & df[previous].notna()]
    if both.empty:
        return [KeyFigure("total", current, float(df[current].sum()))]
    now, before = float(both[current].sum()), float(both[previous].sum())
    figures = [KeyFigure("total", current, now), KeyFigure("total", previous, before)]
    if before > 0:
        figures.append(KeyFigure("change", current, (now / before - 1) * 100, against=previous))
    return figures


def _largest_share(df: pd.DataFrame, x: str, y: str, fmt) -> list[KeyFigure]:
    values = pd.to_numeric(df[y]).clip(lower=0)
    total = float(values.sum())
    if total <= 0:
        return []
    top = df.loc[values.idxmax()]
    return [KeyFigure("share", y, float(values.max()) / total * 100, fmt(top[x]))]


def _distribution(ds: Dataset) -> list[KeyFigure]:
    """Histograms: one value per row (e.g. one per order)."""
    values = pd.to_numeric(ds.df[ds.x], errors="coerce").dropna()
    if values.empty:
        return []
    return [
        KeyFigure("count", ds.x, float(len(values))),
        KeyFigure("median", ds.x, float(values.median())),
        KeyFigure("average", ds.x, float(values.mean())),
    ]


def _long_format(ds: Dataset) -> list[KeyFigure]:
    """One row per (x, series) pair, e.g. revenue per day per country. Only the single
    highest point is unambiguous here; totals would mix the series."""
    y = ds.y[0]
    rows = ds.df[ds.df[y].notna()]
    if rows.empty:
        return []
    top = rows.loc[pd.to_numeric(rows[y]).idxmax()]
    fmt = _formatter(ds.df[ds.x])
    return [KeyFigure("highest", y, float(top[y]), f"{fmt(top[ds.x])} · {top[ds.series]}")]
