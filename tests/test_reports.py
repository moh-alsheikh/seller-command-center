"""Tests for on-the-fly reports: data sources, charts, the builder, the tool, the API, the UI."""

import json

import openpyxl
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from scc.agents.hub import HubRuntime
from scc.api.app import create_app
from scc.config import Settings
from scc.reports import charts, sources
from scc.reports.builder import build_report, sheet_name, text_direction
from scc.reports.figures import KeyFigure, is_time_axis, key_figures
from scc.reports.verify import (
    extract_claims,
    known_numbers,
    reproduce,
    unsupported_numbers,
)
from scc.runtime.events import Finished, ToolReturned
from scc.store.app_db import AppStore
from scc.tools._common import ToolContext, ToolInputError
from scc.tools.reports import build_server
from scc.ui.controller import ChatController, report_from_result
from tests.conftest import AS_OF


@pytest.fixture
def ctx(retail_db):
    return ToolContext(db_path=retail_db, as_of=AS_OF)


@pytest.fixture
def store(tmp_path):
    return AppStore(tmp_path / "app.sqlite")


def spec(**overrides):
    base = {
        "title": "Sales overview",
        "summary": "Revenue by month and by country.",
        "charts": [
            {"title": "Revenue by month", "type": "line",
             "data": {"source": "revenue_trend", "params": {"group_by": "month"}}},
            {"title": "Share by country", "type": "pie",
             "data": {"source": "revenue_by_country", "params": {"limit": 2}}},
        ],
    }  # fmt: skip
    return base | overrides


# --- sources ----------------------------------------------------------------------------------


def test_curated_sources_use_the_tested_analytics(con):
    trend = sources.fetch_dataset(con, AS_OF, {"source": "revenue_trend", "params": {}})
    assert trend.x == "period" and trend.y == ["net_revenue"]
    assert trend.df["net_revenue"].sum() == pytest.approx(96.0)  # 100 gross - 4 refunded

    countries = sources.fetch_dataset(
        con, AS_OF, {"source": "revenue_by_country", "params": {"limit": 2}}
    )
    # UK 48, Germany 38, France 10 -> top 2 plus "Other".
    assert list(countries.df["country"]) == ["United Kingdom", "Germany", "Other"]
    assert list(countries.df["net_revenue"]) == [48.0, 38.0, 10.0]

    top = sources.fetch_dataset(con, AS_OF, {"source": "top_products", "params": {"limit": 1}})
    assert top.df.iloc[0]["product"].startswith("10001 RED MUG")

    orders = sources.fetch_dataset(con, AS_OF, {"source": "order_values", "params": {}})
    assert orders.y == [] and len(orders.df) == 6  # one value per order, for a histogram


def test_compare_previous_year(con):
    ds = sources.fetch_dataset(con, AS_OF, {"source": "revenue_trend", "params": {
        "start": "2011-11-01", "end": "2011-12-09", "compare_previous_year": True}})  # fmt: skip
    assert ds.y == ["2011", "2010"]
    nov = ds.df[ds.df["period"].astype(str) == "2011-11-01"].iloc[0]
    assert nov["2011"] == pytest.approx(26.0)  # Germany 30 - 4 refund
    assert nov["2010"] == pytest.approx(20.0)  # Nov 2010: the UK mug order


def test_compare_previous_year_with_no_earlier_data(con):
    """The first year of the data has nothing to compare with: an empty series, not a crash."""
    ds = sources.fetch_dataset(con, AS_OF, {"source": "revenue_trend", "params": {
        "start": "2010-11-01", "end": "2010-12-31", "compare_previous_year": True}})  # fmt: skip
    assert ds.y == ["2010", "2009"] and len(ds.df) == 2
    assert ds.df["2009"].isna().all()


@pytest.mark.parametrize(
    "data,message",
    [
        ({"source": "nope"}, "Unknown source"),
        ({}, "exactly one"),
        ({"source": "revenue_trend", "sql": "SELECT 1"}, "exactly one"),
        ({"source": "revenue_trend", "params": {"metric": "profit"}}, "metric must be one of"),
        ({"source": "revenue_trend", "params": {"start": "May"}}, "YYYY-MM-DD"),
        ({"source": "revenue_trend", "params": {"group_by": "week",
                                                "compare_previous_year": True}}, "month"),
        ({"source": "product_trend", "params": {}}, "stock_code"),
        ({"source": "top_products", "params": {"country": "Narnia"}}, "Unknown country"),
    ],
)  # fmt: skip
def test_source_errors_are_readable(con, data, message):
    with pytest.raises(ToolInputError, match=message):
        sources.fetch_dataset(con, AS_OF, data)


def test_sql_source(con):
    ds = sources.fetch_dataset(con, AS_OF, {
        "sql": "SELECT country, SUM(revenue) AS revenue FROM sales GROUP BY 1 ORDER BY 2 DESC",
        "x": "country", "y": ["revenue"]})  # fmt: skip
    assert list(ds.df["country"]) == ["United Kingdom", "Germany", "France"]
    assert ds.origin.endswith("LIMIT 500")  # guarded and capped


@pytest.mark.parametrize(
    "data,message",
    [
        ({"sql": "DELETE FROM sales", "x": "a", "y": ["b"]}, "rejected"),
        ({"sql": "SELECT * FROM read_csv('/etc/hosts')", "x": "a", "y": ["b"]}, "rejected"),
        ({"sql": "SELECT country FROM sales", "x": "country", "y": ["revenue"]}, "Missing"),
        ({"sql": "SELECT country, country AS c2 FROM sales", "x": "country", "y": ["c2"]},
         "no numbers"),
    ],
)  # fmt: skip
def test_sql_source_errors(con, data, message):
    with pytest.raises(ToolInputError, match=message):
        sources.fetch_dataset(con, AS_OF, data)


# --- key figures ------------------------------------------------------------------------------
# Hand-checked from the fixture (conftest.py). Net revenue by month: Nov 2010 20, Dec 2010 12,
# Oct 2011 10, Nov 2011 26 (30 - 4 refunded), Dec 2011 28 (18 + 10).


def figures(con, data, chart_type="line") -> list[str]:
    return [f.text() for f in key_figures(sources.fetch_dataset(con, AS_OF, data), chart_type)]


def test_key_figures_for_a_trend(con):
    assert figures(con, {"source": "revenue_trend", "params": {}}) == [
        "Total net revenue: 96",
        "Highest net revenue: 28 (2011-12)",
        "Lowest net revenue: 10 (2011-10)",
        "Latest net revenue: 28 (2011-12)",
    ]


def test_no_total_for_distinct_counts(con):
    """Customers per month don't add up (a customer can buy in several months)."""
    got = figures(con, {"source": "revenue_trend", "params": {"metric": "customers"}})
    assert not any(f.startswith("Total") for f in got) and got[0].startswith("Highest")


def test_key_figures_compare_with_last_year(con):
    data = {"source": "revenue_trend", "params": {
        "start": "2011-11-01", "end": "2011-12-09", "compare_previous_year": True}}  # fmt: skip
    got = figures(con, data, "grouped")
    # 2011: 26 + 28 = 54. Same days of 2010: 20 + 12 = 32. 54 / 32 - 1 = +68.75%.
    assert got[:3] == ["Total 2011: 54", "Total 2010: 32",
                       "Change on a year earlier: +68.8% (2011 vs 2010)"]  # fmt: skip


def test_no_change_without_last_year_data(con):
    data = {"source": "revenue_trend", "params": {
        "start": "2010-11-01", "end": "2010-12-31", "compare_previous_year": True}}  # fmt: skip
    got = figures(con, data, "grouped")
    assert got[0] == "Total 2010: 32" and not any("Change" in f for f in got)


def test_key_figures_for_shares_rankings_and_distributions(con):
    pie = figures(con, {"source": "revenue_by_country", "params": {"limit": 2}}, "pie")
    assert pie == ["Total net revenue: 96", "Highest net revenue: 48 (United Kingdom)",
                   "Largest share of net revenue: 50.0% (United Kingdom)"]  # fmt: skip
    # A ranking shows only the top N, so there is no total and no "lowest".
    assert figures(con, {"source": "top_products", "params": {}}, "bar") == [
        "Highest net revenue: 56 (10001 RED MUG)"]  # fmt: skip
    # Orders: 20, 12, 10, 30, 18, 10.
    assert figures(con, {"source": "order_values"}, "histogram") == [
        "Number of values: 6", "Median order value: 15", "Average order value: 16.67"]  # fmt: skip


def test_key_figures_for_sql_charts(con):
    """For SQL, code can't know if a column adds up: no total (except a pie, by definition)."""
    monthly = {"sql": "SELECT strftime(invoice_day, '%Y-%m') AS month, SUM(revenue) AS revenue "
                      "FROM sales GROUP BY 1", "x": "month", "y": ["revenue"]}  # fmt: skip
    assert figures(con, monthly) == [
        "Highest revenue: 30 (2011-11)", "Lowest revenue: 10 (2011-10)",
        "Latest revenue: 28 (2011-12)"]  # fmt: skip
    assert figures(con, monthly, "pie")[0] == "Total revenue: 100"
    series = {"sql": "SELECT country, invoice_day, SUM(revenue) AS revenue FROM sales "
                     "GROUP BY 1, 2",
              "x": "invoice_day", "y": ["revenue"], "series": "country"}  # fmt: skip
    assert figures(con, series) == ["Highest revenue: 30 (2011-11-20 · Germany)"]


def test_key_figure_formatting():
    assert KeyFigure("total", "revenue", 1234567.891).text() == "Total revenue: 1,234,567.89"
    assert KeyFigure("change", "2026", -3.04, against="2025").formatted() == "-3.0%"
    assert is_time_axis(pd.Series(["2026-01", "2026-02"]))
    assert not is_time_axis(pd.Series(["Germany", "2026-02"]))
    empty = sources.Dataset(pd.DataFrame({"x": [], "y": []}), "x", ["y"])
    assert key_figures(empty, "line") == []


# --- number check and reproduction (verify.py) ----------------------------------------------


@pytest.mark.parametrize(
    "text,claims",
    [
        ("Revenue doubled to £50 million in 2026", ["£50 million"]),
        ("Up +2.8% vs 2025; top 10 products, 1-13 November", ["+2.8%"]),
        ("Data up to 2026-11-13, the last 12 months", []),
        ("85123A sold 4,725 units; 22423 too", ["4,725", "22423"]),
        ("8.5 more and £8.5m and 3.5k", ["8.5", "£8.5m", "3.5k"]),
        ("ارتفعت ٢٫٨٪ إلى 8.5 مليون في ٢٠٢٦", ["2.8%", "8.5 مليون"]),
    ],
)  # fmt: skip
def test_extract_claims(text, claims):
    assert [c.text for c in extract_claims(text)] == claims


def test_claims_match_at_the_precision_written():
    [m] = extract_claims("£8.5m")
    assert (m.value, m.tolerance) == (8_500_000, 50_000)
    known = known_numbers([[{"month": "2026-10", "revenue": 8_520_270.75, "growth_pct": 0.028}]],
                          [(12.0, True)])  # fmt: skip
    assert unsupported_numbers({"title": "£8.5m"}, known) == []
    assert unsupported_numbers({"title": "£8.6m"}, known) == ["'£8.6m' (title)"]
    assert unsupported_numbers({"title": "8,520,271"}, known) == []  # rounded to the pound
    # A percentage must match a percentage: a key figure, or a rate column (0.028 = 2.8%).
    assert unsupported_numbers({"title": "+12% and 2.8%"}, known) == []
    assert unsupported_numbers({"title": "1,000 is not 1,000%"}, known) == [
        "'1,000' (title)", "'1,000%' (title)"]  # fmt: skip


async def test_made_up_number_rejects_the_report(ctx, store, tmp_path):
    bad = spec(summary="Revenue reached £5,000 and grew 12% on last year.")
    with pytest.raises(ToolInputError) as err:
        await build_report(bad, ctx, store, session_id=None, reports_dir=tmp_path / "r")
    message = str(err.value)
    assert "'£5,000' (summary)" in message and "'12%' (summary)" in message
    assert "Total net revenue: 96" in message  # the real figures, so the agent can fix it
    assert not (tmp_path / "r").exists() and store.list_reports() == []


async def test_real_numbers_are_accepted(ctx, store, tmp_path):
    """Numbers that are in the data or the key figures pass: a total, a share, a cell."""
    good = spec(summary="Net revenue totalled £96. The UK brought 50% of it (£48).")
    info = await build_report(good, ctx, store, session_id=None, reports_dir=tmp_path)
    assert info.folder.exists()


async def test_saved_report_reproduces_from_the_database(ctx, store, tmp_path, con):
    info = await build_report(spec(), ctx, store, session_id=None, reports_dir=tmp_path)
    record = json.loads((info.folder / "report.json").read_text())
    assert reproduce(record, con, AS_OF) == []

    record["data"][1][0]["net_revenue"] = 480.0  # someone edited the saved numbers
    assert reproduce(record, con, AS_OF) == ["chart 2: saved data differs from the database"]
    record["spec"]["charts"][0]["data"] = {"source": "nope"}
    assert "chart 1: cannot re-run" in reproduce(record, con, AS_OF)[0]


# --- charts -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "chart_type,trace",
    [("line", "scatter"), ("area", "scatter"), ("column", "bar"), ("grouped", "bar"),
     ("stacked", "bar"), ("bar", "bar"), ("pie", "pie")],
)  # fmt: skip
def test_every_chart_type_builds(con, chart_type, trace):
    ds = sources.fetch_dataset(con, AS_OF, {"source": "revenue_by_country", "params": {}})
    fig = charts.make_figure(ds, chart_type)
    assert fig.data[0].type == trace


def test_histogram_and_series(con):
    hist = charts.make_figure(sources.fetch_dataset(con, AS_OF, {"source": "order_values"}),
                              "histogram")  # fmt: skip
    assert hist.data[0].type == "histogram"
    ds = sources.fetch_dataset(con, AS_OF, {
        "sql": "SELECT country, invoice_day, SUM(revenue) AS revenue FROM sales GROUP BY 1, 2",
        "x": "invoice_day", "y": ["revenue"], "series": "country"})  # fmt: skip
    assert len(charts.make_figure(ds, "line").data) == 3  # one line per country


def test_chart_validation(con):
    ds = sources.fetch_dataset(con, AS_OF, {"source": "order_values"})
    with pytest.raises(ToolInputError, match="needs at least one y"):
        charts.make_figure(ds, "column")
    with pytest.raises(ToolInputError, match="Chart type"):
        charts.make_figure(ds, "radar")


# --- builder ----------------------------------------------------------------------------------


async def test_build_report_writes_everything(ctx, store, tmp_path):
    info = await build_report(spec(), ctx, store, session_id="s1", reports_dir=tmp_path)
    files = sorted(p.name for p in info.folder.iterdir())
    assert files == ["chart-1.json", "chart-2.json", "data.xlsx", "report.html", "report.json"]
    assert info.url == f"/reports/{info.id}" and len(info.id) == 32
    [row] = store.list_reports()
    assert (row["id"], row["session_id"], row["chart_count"]) == (info.id, "s1", 2)

    html = (info.folder / "report.html").read_text()
    assert "window.print()" in html and f"/reports/{info.id}/data.xlsx" in html
    assert 'dir="ltr"' in html and "/reports/assets/plotly.min.js" in html

    book = openpyxl.load_workbook(info.folder / "data.xlsx")
    assert book.sheetnames == [
        "Summary", "Key figures", "1 Revenue by month", "2 Share by country"]  # fmt: skip
    record = json.loads((info.folder / "report.json").read_text())
    assert record["as_of"] == "2011-12-09" and len(record["data"]) == 2


async def test_key_figures_appear_everywhere(ctx, store, tmp_path):
    """The figures computed by code are on the page, in Excel, in report.json and in the
    tool result, and the page says the summary was written by the AI."""
    info = await build_report(spec(), ctx, store, session_id=None, reports_dir=tmp_path)
    html = (info.folder / "report.html").read_text()
    assert 'class="figures"' in html and "Summary written by the AI assistant" in html
    assert "Total net revenue" in html and '<b dir="ltr">96</b>' in html

    sheet = openpyxl.load_workbook(info.folder / "data.xlsx")["Key figures"]
    rows = list(sheet.iter_rows(values_only=True))
    assert rows[0] == ("Chart", "Figure", "Value", "Unit", "Where")
    assert ("Share by country", "Largest share of net revenue", 50, "%", "United Kingdom") in rows

    record = json.loads((info.folder / "report.json").read_text())
    assert record["key_figures"][0][0] == {
        "kind": "total", "column": "net_revenue", "value": 96.0,
        "at": "", "against": ""}  # fmt: skip

    result = info.to_result()["key_figures"]
    assert result[0]["chart"] == "Revenue by month"
    assert "Highest net revenue: 28 (2011-12)" in result[0]["figures"]


async def test_arabic_report_has_arabic_labels(ctx, store, tmp_path):
    info = await build_report(spec(title="نتائج المبيعات"), ctx, store, session_id=None,
                              reports_dir=tmp_path)  # fmt: skip
    html = (info.folder / "report.html").read_text()
    assert "إجمالي net revenue" in html and "كتب المساعد الذكي" in html


async def test_agent_text_is_escaped(ctx, store, tmp_path):
    evil = spec(title="<img src=x onerror=alert(1)>", summary="<script>alert(1)</script>")
    info = await build_report(evil, ctx, store, session_id=None, reports_dir=tmp_path)
    html = (info.folder / "report.html").read_text()
    assert "<script>alert(1)</script>" not in html and "<img src=x" not in html
    assert "&lt;script&gt;" in html


async def test_invalid_chart_writes_nothing(ctx, store, tmp_path):
    bad = spec(
        charts=[
            {
                "title": "x",
                "type": "pie",
                "data": {"source": "revenue_trend", "params": {"metric": "profit"}},
            }
        ]
    )
    with pytest.raises(ToolInputError, match="Chart 1"):
        await build_report(bad, ctx, store, session_id=None, reports_dir=tmp_path / "reports")
    assert not (tmp_path / "reports").exists() and store.list_reports() == []


def test_text_direction_and_sheet_names():
    assert text_direction({"title": "نتائج مبيعات 2026"}) == "rtl"
    assert text_direction({"title": "Sales", "language": "ar"}) == "rtl"
    assert text_direction({"title": "Sales", "summary": "All good"}) == "ltr"
    name = sheet_name(3, "Revenue: this/that [by month] * a very long title indeed")
    assert len(name) <= 31 and not set(name) & set("[]:*?/\\")


# --- tool ------------------------------------------------------------------------------------


async def test_create_report_tool(ctx, store, tmp_path):
    server = build_server(ctx, store, "s1", tmp_path)
    assert server.key == "reports"
    result = await server.tools["create_report"].handler(spec())
    body = json.loads(result["content"][0]["text"])
    assert body["result"]["charts"] == ["Revenue by month", "Share by country"]

    bad = await server.tools["create_report"].handler(spec(charts=[]))
    assert bad["is_error"] and "1 to 6 charts" in bad["content"][0]["text"]


# --- API -------------------------------------------------------------------------------------


@pytest.fixture
def client(retail_db, tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    rt = HubRuntime(settings=settings.model_copy(update={"as_of_date": AS_OF}),
                    store=AppStore(tmp_path / "app.sqlite"),
                    tool_ctx=ToolContext(db_path=retail_db, as_of=AS_OF))  # fmt: skip
    return TestClient(create_app(rt, mount_ui=False)), rt


async def test_report_routes(client):
    http, rt = client
    info = await build_report(spec(), rt.tool_ctx, rt.store, session_id=None,
                              reports_dir=rt.settings.reports_dir)  # fmt: skip
    page = http.get(f"/reports/{info.id}")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    excel = http.get(f"/reports/{info.id}/data.xlsx")
    assert excel.status_code == 200 and "spreadsheetml" in excel.headers["content-type"]
    assert http.get("/reports/assets/plotly.min.js").status_code == 200
    assert http.get("/api/reports").json()[0]["id"] == info.id

    assert http.get("/reports/" + "0" * 32).status_code == 404  # unknown
    assert http.get("/reports/..%2F..%2Fetc%2Fpasswd").status_code == 404  # not an id


# --- UI ---------------------------------------------------------------------------------------


def report_event(ok=True):
    payload = {"result": {"report_id": "a" * 32, "title": "T", "url": "/reports/x",
                          "excel_url": "/reports/x/data.xlsx", "charts": ["c"]}}  # fmt: skip
    return ToolReturned("t9", "mcp__reports__create_report", json.dumps(payload), not ok,
                        "report_designer", "a1")  # fmt: skip


def test_report_from_result():
    assert report_from_result(report_event())["title"] == "T"
    assert report_from_result(report_event(ok=False)) is None
    other = ToolReturned("t1", "mcp__sales__run_sql", "{}", False, "sales_analyst", "a1")
    assert report_from_result(other) is None


async def test_controller_shows_report_after_the_answer():
    calls = []

    class View:
        async def stream(self, text):
            calls.append("stream")  # noqa: E704

        async def end_text(self):
            calls.append("end_text")  # noqa: E704

        async def step_start(self, *a):
            calls.append("step_start")  # noqa: E704

        async def step_end(self, *a, **k):
            calls.append("step_end")  # noqa: E704

        async def footer(self, text):
            calls.append("footer")  # noqa: E704

        async def notice(self, text):
            calls.append("notice")  # noqa: E704

        async def ask_approval(self, *a):
            return True  # noqa: E704

        async def show_report(self, report):
            calls.append(f"report:{report['title']}")  # noqa: E704

    c = ChatController(View(), approval_timeout_s=60)
    await c.handle(report_event())
    assert "report:T" not in calls  # not in the middle of the answer
    await c.handle(Finished("sdk", "success", False, 2, 100, 0.01, "done"))
    assert calls[-2:] == ["footer", "report:T"]  # after the answer and its footer
