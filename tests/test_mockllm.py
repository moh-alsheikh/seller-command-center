"""Tests for the mock LLM: the scripted brain, the fake Messages API, and the real CLI on it."""

import json
from datetime import date

import jsonschema
import pytest
from fastapi.testclient import TestClient

from scc.agents.hub import HubRuntime, render_hub_prompt
from scc.agents.spokes import SPOKES, build_spokes, render_prompt
from scc.config import Settings
from scc.mockllm import brain
from scc.mockllm.server import create_mock_app
from scc.reports.builder import validate_spec
from scc.store.app_db import AppStore
from scc.tools import build_servers
from scc.tools._common import ToolContext
from scc.tools.reports import build_server as build_reports_server
from tests.conftest import AS_OF

CLI_PREFIX = "x-anthropic-billing-header: cc_version=2.1.325; cc_entrypoint=sdk-py\n"


def request(system: str, *messages, tools=("Agent",)) -> dict:
    """A /v1/messages body shaped like the CLI's (system blocks, trailing system message)."""
    return {
        "model": "claude-test",
        "system": [{"type": "text", "text": CLI_PREFIX + system}],
        "messages": [*messages, {"role": "system", "content": [{"type": "text", "text": "ctx"}]}],
        "tools": [{"name": t} for t in tools],
        "stream": True,
    }


def user(text):
    return {"role": "user", "content": text}


def tool_result(text, is_error=False):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                         "content": [{"type": "text", "text": text}],
                                         "is_error": is_error}]}  # fmt: skip


@pytest.fixture
def settings():
    return Settings(_env_file=None, as_of_date=date(2026, 11, 13))


# --- who is calling (from the REAL rendered prompts, so prompt edits can't break the mock) ---


def test_roles_from_real_prompts(settings):
    assert brain.role_of(request(render_hub_prompt(settings))) == "hub"
    for name in SPOKES:
        assert brain.role_of(request(render_prompt(name, settings.as_of_date))) == name
    assert brain.role_of(request("Generate a short title for this chat")) == "other"


def test_latest_user_text_in_a_multi_turn_chat():
    req = request("x", user("2026 revenue"), {"role": "assistant", "content": []},
                  user("Create a purchase order"))  # fmt: skip
    assert brain.latest_user_text(req) == "Create a purchase order"


def test_merged_turns_new_question_then_its_tool_result():
    """The CLI's merged shapes (seen live): the server's memory of answered results decides."""
    answered = {"old"}  # turn 1's tool result was already answered
    old = {"type": "tool_result", "tool_use_id": "old", "content": "old"}
    question = {"type": "text", "text": "Create a purchase order"}
    answer, call = {"type": "text", "text": "answer"}, {"type": "tool_use", "id": "old"}
    merged_assistant = {"role": "assistant", "content": [answer, call]}
    new_turn = request("x", merged_assistant, {"role": "user", "content": [old, question]})
    assert brain.new_tool_results(new_turn, answered) == []
    assert brain.latest_user_text(new_turn) == "Create a purchase order"

    po_result = {"type": "tool_result", "tool_use_id": "po", "content": "declined"}
    follow = request("x", merged_assistant, {"role": "user", "content": [old, po_result, question]})
    assert brain.new_tool_results(follow, answered) == [po_result]


def test_follow_up_detection_skips_the_trailing_system_message():
    first = request("x", user("hi"))
    call = {"role": "assistant", "content": [{"type": "tool_use", "id": "t1"}]}
    follow = request("x", user("hi"), call, tool_result("{}"))
    assert brain.new_tool_results(first) == []
    assert len(brain.new_tool_results(follow)) == 1


# --- hub ------------------------------------------------------------------------------------


def hub_req(settings, text, tools=("Agent",)):
    return request(render_hub_prompt(settings), user(text), tools=tools)


@pytest.mark.parametrize(
    "text,spoke",
    [("2026 revenue", "sales_analyst"), ("What should I restock?", "inventory_planner"),
     ("Who are my best customers?", "customer_insights"),
     ("price of 22423 in EUR", "pricing_strategist"),
     ("نتائج مبيعات 2026", "sales_analyst"), ("تقرير حالة المستودعات", "inventory_planner"),
     ("hello", "sales_analyst")],
)  # fmt: skip
def test_hub_routes_by_keywords(settings, text, spoke):
    [first, *_] = brain.reply(hub_req(settings, text))
    assert first["name"] == "Agent" and first["input"]["subagent_type"] == spoke


def test_hub_uses_whichever_launcher_exists(settings):
    [call] = brain.reply(hub_req(settings, "2026 revenue", tools=("Task",)))
    assert call["name"] == "Task"


@pytest.mark.parametrize(
    "text,report",
    [("2026 revenue", False), ("2026 revenue with a report", True), ("تقرير المبيعات", True),
     ("2026 revenue\n<request_options>Report: ON</request_options>", True),
     ("a chart please\n<request_options>Report: OFF</request_options>", False)],
)  # fmt: skip
def test_hub_report_decision(settings, text, report):
    spokes = [c["input"]["subagent_type"] for c in brain.reply(hub_req(settings, text))]
    assert ("report_designer" in spokes) is report


def test_hub_purchase_order_goes_to_the_gated_tool(settings):
    tools = ("Agent", "mcp__actions__create_purchase_order")
    [call] = brain.reply(hub_req(settings, "Create a purchase order for 40 units of 85123A", tools))
    assert call["name"] == "mcp__actions__create_purchase_order"
    assert call["input"]["lines"] == [{"stock_code": "85123A", "quantity": 40}]


def test_hub_followup_cleans_the_hand_back_and_follows_the_language(settings):
    wrapped = ("<tools-used-before-summary>x</tools-used-before-summary>\n[Subagent hand-back] "
               "The text below is...\n\n**Answer:** (mock) sales analyst results: 42")  # fmt: skip
    call = {"role": "assistant", "content": [{"type": "tool_use", "id": "t1"}]}
    req = request(render_hub_prompt(settings), user("نتائج مبيعات"), call, tool_result(wrapped))
    [block] = brain.reply(req)
    assert block["text"].startswith(brain.MOCK_NOTE_AR)
    assert "**Answer:** (mock) sales analyst results: 42" in block["text"]
    assert "hand-back" not in block["text"]


# --- spokes: the mock may only call tools the spoke really has, with valid input ------------


def test_spoke_calls_match_their_tools_and_schemas(retail_db, tmp_path, settings):
    ctx = ToolContext(db_path=retail_db, as_of=AS_OF)
    servers = build_servers(ctx)
    reports = build_reports_server(ctx, AppStore(tmp_path / "a.sqlite"), None, tmp_path)
    servers[reports.key] = reports
    agents = build_spokes(servers, settings)
    for name, agent in agents.items():
        req = request(render_prompt(name, settings.as_of_date), user("2026 revenue"),
                      tools=agent.tools)  # fmt: skip
        [call] = brain.reply(req)
        assert call["name"] in agent.tools, name
        server, _, short = call["name"].removeprefix("mcp__").partition("__")
        jsonschema.validate(call["input"], servers[server].tools[short].input_schema)


def test_mock_report_spec_is_valid():
    spec = brain.report_spec(date(2026, 11, 13), "تقرير")
    validate_spec(spec)
    assert spec["language"] == "ar" and len(spec["charts"]) == 3


def test_spoke_followup_summarises_real_rows():
    rows = json.dumps({"rows": [{"month": "2026-01-01", "net": 1.5}] * 7})
    [block] = brain.spoke_followup("sales_analyst", {}, [tool_result(rows)["content"][0]])
    assert "month: 2026-01-01, net: 1.5" in block["text"] and "2 more rows" in block["text"]
    [err] = brain.spoke_followup("sales_analyst", {}, [{"content": "boom", "is_error": True}])
    assert "error" in err["text"]


# --- the fake Messages API -------------------------------------------------------------------


def test_server_non_stream_and_stream(settings):
    client = TestClient(create_mock_app())
    body = hub_req(settings, "2026 revenue")
    msg = client.post("/v1/messages", json={**body, "stream": False}).json()
    assert msg["type"] == "message" and msg["stop_reason"] == "tool_use"
    assert msg["usage"] == {"input_tokens": 0, "output_tokens": 0}  # -> $0 in the CLI

    stream = client.post("/v1/messages", json=body).text
    events = [ln.split(": ", 1)[1] for ln in stream.splitlines() if ln.startswith("event: ")]
    assert events[0] == "message_start" and events[-2:] == ["message_delta", "message_stop"]
    assert "content_block_delta" in events
    assert "input_json_delta" in client.post("/v1/messages", json=body).text

    assert client.post("/v1/messages/count_tokens", json=body).json()["input_tokens"] > 0
    assert client.get("/v1/models").status_code == 404
    seen = client.get("/__mock/requests").json()
    assert seen[0]["role"] == "hub"


# --- the real Claude Code CLI against the mock (offline, $0) ---------------------------------


@pytest.fixture
def mock_runtime(retail_db, tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, llm_mode="mock")
    return HubRuntime(settings=settings, store=AppStore(tmp_path / "app.sqlite"),
                      tool_ctx=ToolContext(db_path=retail_db, as_of=AS_OF))  # fmt: skip


@pytest.mark.integration
async def test_cli_runs_end_to_end_on_the_mock(mock_runtime):
    from scc.permissions import auto_policy
    from scc.runtime.agent_session import AgentSession
    from scc.runtime.events import Finished, SpokeStarted, ToolCalled

    async with AgentSession(mock_runtime, on_approval=auto_policy(False, "test")) as s:
        events = [e async for e in s.ask("2011 revenue")]
        po_events = [e async for e in s.ask("Create a purchase order for 5 units of 10001")]

    assert [e.agent for e in events if isinstance(e, SpokeStarted)] == ["sales_analyst"]
    assert "mcp__sales__revenue_summary" in [e.name for e in events if isinstance(e, ToolCalled)]
    [done] = [e for e in events if isinstance(e, Finished)]
    assert done.subtype == "success" and done.cost_usd == 0
    # The purchase order went through the real approval policy (denied) and wrote nothing.
    assert any(isinstance(e, Finished) for e in po_events)
    [approval] = mock_runtime.store.list_approvals()
    assert approval["status"] == "denied" and mock_runtime.store.list_purchase_orders() == []
