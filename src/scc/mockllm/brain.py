"""The mock "model": decides each reply from the request alone. Pure and deterministic.

A request is the JSON body the Claude Code CLI sends to POST /v1/messages:
``{"model", "system", "messages", "tools", "stream", ...}``. The reply is a list of content
blocks (``{"type": "text", ...}`` or ``{"type": "tool_use", ...}``).

Who is calling is read from the system prompt (our own prompt files), and whether this is a
first step or a follow-up is read from the last message (tool results present or not).
"""

from __future__ import annotations

import itertools
import json
import re
from datetime import date
from typing import Any

MOCK_NOTE = "🧪 Mock answer: no language model was called; figures come from the real tools."
MOCK_NOTE_AR = "🧪 إجابة تجريبية: لم يُستدعَ أي نموذج لغوي؛ الأرقام من الأدوات الحقيقية."

SPOKES = (
    "sales analyst", "customer insights", "inventory planner", "pricing strategist",
    "listing writer", "report designer",
)  # fmt: skip

# Seller words -> specialist (English and Arabic). First match order = priority.
ROUTES: list[tuple[str, tuple[str, ...]]] = [
    ("inventory_planner", ("restock", "reorder", "stock", "inventory", "forecast", "مستودع",
                           "مخزون", "المخزون")),
    ("customer_insights", ("customer", "segment", "churn", "loyal", "عملاء", "العملاء")),
    ("pricing_strategist", ("price", "pricing", "eur", "usd", "currency", "سعر", "أسعار")),
    ("listing_writer", ("listing", "describe the product", "وصف")),
    ("sales_analyst", ("revenue", "sales", "orders", "growth", "مبيعات", "إيرادات", "نمو")),
]  # fmt: skip
REPORT_WORDS = ("report", "chart", "graph", "تقرير", "رسم")
PO_WORDS = ("purchase order", "po ", "أمر شراء")

_ids = itertools.count(1)
ARABIC = re.compile(r"[؀-ۿ]")
DATE_IN_PROMPT = re.compile(r"\((\d{4}-\d{2}-\d{2})\)")


# --------------------------------------------------------------------------------------------
# Reading the request
# --------------------------------------------------------------------------------------------


def _text(content: Any) -> str:
    """All text in a message content (a string or a list of blocks)."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(parts)


def system_text(request: dict) -> str:
    return _text(request.get("system"))


def role_of(request: dict) -> str:
    """'hub', a spoke name such as 'sales_analyst', or 'other' (CLI side calls).

    Matched on each prompt's opening line. Spokes are checked first: their shared rules also
    mention "the chief of staff" (whom they report to).
    """
    system = system_text(request)
    for name in SPOKES:
        if f"You are the **{name}**" in system:
            return name.replace(" ", "_")
    if "You are the **chief of staff**" in system:
        return "hub"
    return "other"


def _blocks(content: Any) -> list[dict]:
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def new_tool_results(request: dict, answered: set[str] | None = None) -> list[dict]:
    """Tool results the model has not reacted to yet (empty = a new question).

    The CLI resends the whole conversation and merges turns in ways that make position
    misleading (seen live: [old answer text, new tool_use] in one assistant message and
    [old result, new result, new question] in one user message). So the mock remembers which
    tool results it has already answered (``answered``, kept by the server). Tool-use ids are
    unique, so "not answered yet" is exact, whatever the order.
    """
    answered = answered if answered is not None else set()
    return [
        b
        for m in request.get("messages") or []
        if m.get("role") == "user"
        for b in _blocks(m.get("content"))
        if b.get("type") == "tool_result" and b.get("tool_use_id") not in answered
    ]


def all_text(request: dict) -> str:
    """Every text in the conversation, including injected context (e.g. request options)."""
    return "\n".join(_text(m.get("content")) for m in request.get("messages") or [])


def latest_user_text(request: dict) -> str:
    """The latest request in words: the seller's newest message (hub; a chat carries the whole
    history and the CLI may merge it with old tool results) or the delegated task (spoke)."""
    for message in reversed(request.get("messages") or []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            text = strip_injected(_text([b for b in _blocks(content) if b.get("type") == "text"]))
        else:
            text = strip_injected(str(content or ""))
        if text:
            return text
    return ""


_INJECTED = re.compile(r"<(seller_preferences|request_options|system-reminder)>.*?</\1>", re.S)


def strip_injected(text: str) -> str:
    """The seller's own words, without blocks our hooks (or the CLI) add to the message."""
    return _INJECTED.sub("", text).strip()


def tool_names(request: dict) -> set[str]:
    return {t.get("name", "") for t in request.get("tools") or []}


def as_of_from(request: dict) -> date:
    match = DATE_IN_PROMPT.search(system_text(request))
    return date.fromisoformat(match.group(1)) if match else date.today()


def is_arabic(text: str) -> bool:
    return bool(ARABIC.search(text))


# --------------------------------------------------------------------------------------------
# Building replies
# --------------------------------------------------------------------------------------------


def _tool_use(name: str, tool_input: dict) -> dict:
    return {"type": "tool_use", "id": f"toolu_mock_{next(_ids):06d}", "name": name,
            "input": tool_input}  # fmt: skip


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def _result_text(block: dict) -> str:
    content = block.get("content")
    return content if isinstance(content, str) else _text(content)


def reply(request: dict, answered: set[str] | None = None) -> list[dict]:
    """The mock model's answer to one /v1/messages request.

    ``answered``: ids of tool results already reacted to (the server keeps one set). Without
    it, every tool result in the request counts as new (enough for single-step unit tests).
    """
    role = role_of(request)
    results = new_tool_results(request, answered)
    if answered is not None:
        answered.update(b.get("tool_use_id") for b in results)
    if role == "hub":
        return hub_followup(request, results) if results else hub_first(request)
    if role == "other":
        return [_text_block("OK")]
    return spoke_followup(role, request, results) if results else spoke_first(role, request)


# --- hub --------------------------------------------------------------------------------------


def wants_report(context: str, seller_text: str) -> bool:
    """Report ON/OFF from the LATEST <request_options> block (the CLI resends earlier turns, so
    an old "Report: ON" can still be in the context); otherwise (auto) only when the seller's
    own words ask for a report. The CLI's own context text mentions "report" too, so auto
    mode must not scan everything."""
    on, off = context.rfind("Report: ON"), context.rfind("Report: OFF")
    if on != off:  # at least one is present; the later one wins
        return on > off
    lowered = seller_text.lower()
    return any(w in lowered for w in REPORT_WORDS)


def route(user_text: str) -> str:
    lowered = user_text.lower()
    for spoke, words in ROUTES:
        if any(w in lowered for w in words):
            return spoke
    return "sales_analyst"


def hub_first(request: dict) -> list[dict]:
    text = latest_user_text(request)
    context = all_text(request)  # hook context may arrive in a separate message
    names = tool_names(request)
    lowered = text.lower()

    po_tool = "mcp__actions__create_purchase_order"
    if po_tool in names and any(w in lowered for w in PO_WORDS):
        code = re.search(r"\b(\d{5}[A-Z]?)\b", text.upper())
        qty = re.search(r"\b(\d{1,6})\s*(?:units?|pcs|x|وحدة)", lowered)
        lines = [{"stock_code": code.group(1) if code else "85123A",
                  "quantity": int(qty.group(1)) if qty else 10}]  # fmt: skip
        return [_tool_use(po_tool, {"lines": lines, "reason": "Requested by the seller (mock)"})]

    launcher = "Agent" if "Agent" in names else "Task" if "Task" in names else None
    if launcher is None:
        return [_text_block(f"{MOCK_NOTE}\n\nNo specialists are available.")]
    seller_question = strip_injected(text) or text.strip()
    calls = [_tool_use(launcher, {
        "subagent_type": route(text),
        "description": "Mock delegation",
        "prompt": f"Seller's question: {seller_question}",
    })]  # fmt: skip
    if wants_report(context, seller_question):
        calls.append(_tool_use(launcher, {
            "subagent_type": "report_designer",
            "description": "Mock report",
            "prompt": f"Build a report for the seller's question: {seller_question}",
        }))  # fmt: skip
    return calls


_HANDBACK_TAGS = re.compile(r"<tools-used-before-summary>.*?</tools-used-before-summary>", re.S)


def clean_handback(text: str) -> str:
    """A specialist's report without the CLI's wrapper ("[Subagent hand-back] The text below
    is...") and tool-list tags. Our mock reports start at "**Answer:**" or "(mock)"."""
    text = _HANDBACK_TAGS.sub("", text)
    starts = [i for i in (text.find("**Answer:**"), text.find("(mock)")) if i >= 0]
    return (text[min(starts) :] if starts else text).strip()


def hub_followup(request: dict, results: list[dict]) -> list[dict]:
    question = latest_user_text(request)
    note = MOCK_NOTE_AR if is_arabic(question) else MOCK_NOTE
    reports = [clean_handback(_result_text(r)) for r in results]
    body = "\n\n---\n\n".join(r for r in reports if r)
    return [_text_block(f"{note}\n\n{body}".strip())]


# --- spokes -----------------------------------------------------------------------------------


def spoke_first(role: str, request: dict) -> list[dict]:
    as_of = as_of_from(request)
    year_start = f"{as_of.year}-01-01"
    task = latest_user_text(request)
    code = re.search(r"\b(\d{5}[A-Z]?)\b", task.upper())
    calls = {
        "sales_analyst": ("mcp__sales__revenue_summary",
                          {"start": year_start, "group_by": "month"}),
        "customer_insights": ("mcp__customers__rfm_segments", {}),
        "inventory_planner": ("mcp__inventory__forecast_demand", {"top_n": 10}),
        "pricing_strategist": ("mcp__pricing__price_history",
                               {"stock_code": code.group(1) if code else "22423"}),
        "listing_writer": ("mcp__catalog__top_products", {"start": year_start, "limit": 1}),
        "report_designer": ("mcp__reports__create_report", report_spec(as_of, task)),
    }  # fmt: skip
    name, tool_input = calls[role]
    return [_tool_use(name, tool_input)]


def report_spec(as_of: date, task: str) -> dict:
    """A fixed, valid report: trend vs last year, countries, top products (this year)."""
    start = f"{as_of.year}-01-01"
    arabic = is_arabic(task)
    t = (
        ("تقرير تجريبي: المبيعات", "الإيرادات الشهرية مقابل العام السابق",
         "الإيرادات حسب الدولة", "أفضل 10 منتجات")
        if arabic
        else ("Mock report: sales", "Monthly revenue vs previous year", "Revenue by country",
              "Top 10 products")
    )  # fmt: skip
    return {
        "title": t[0],
        "summary": MOCK_NOTE_AR if arabic else MOCK_NOTE,
        "language": "ar" if arabic else "en",
        "charts": [
            {"title": t[1], "type": "grouped", "data": {"source": "revenue_trend", "params": {
                "start": start, "group_by": "month", "compare_previous_year": True}}},
            {"title": t[2], "type": "pie", "data": {"source": "revenue_by_country",
                                                    "params": {"start": start, "limit": 6}}},
            {"title": t[3], "type": "bar", "data": {"source": "top_products",
                                                    "params": {"start": start, "limit": 10}}},
        ],
    }  # fmt: skip


def _summarise(tool_output: str, limit: int = 5) -> str:
    """The first rows of one of our JSON tool envelopes, as readable lines."""
    try:
        data = json.loads(tool_output)
    except (ValueError, TypeError):
        return tool_output[:600]
    if isinstance(data, dict) and isinstance(data.get("rows"), list):
        rows = data["rows"][:limit]
        lines = [", ".join(f"{k}: {v}" for k, v in row.items()) for row in rows]
        more = len(data["rows"]) - len(rows)
        return "\n".join(f"- {line}" for line in lines) + (
            f"\n- … {more} more rows" if more > 0 else ""
        )
    if isinstance(data, dict) and "result" in data:
        return json.dumps(data["result"], ensure_ascii=False)[:600]
    return json.dumps(data, ensure_ascii=False)[:600]


def spoke_followup(role: str, request: dict, results: list[dict]) -> list[dict]:
    output = _result_text(results[0]) if results else ""
    if results and results[0].get("is_error"):
        return [_text_block(f"**Answer:** (mock) the tool returned an error: {output[:300]}")]
    if role == "report_designer":
        try:
            info = json.loads(output)["result"]
            return [_text_block(f"(mock) Report ready: {info['title']} "
                                f"({len(info['charts'])} charts).")]  # fmt: skip
        except (ValueError, KeyError, TypeError):
            return [_text_block("(mock) Report attempted; see the tool result.")]
    name = role.replace("_", " ")
    return [_text_block(f"**Answer:** (mock) {name} results:\n{_summarise(output)}\n\n"
                        "**Caveats:** mock wording; figures are real tool output.")]  # fmt: skip
