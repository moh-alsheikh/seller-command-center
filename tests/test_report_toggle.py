"""The "📊 Report" button: per-message option, enforced by the policy, explained by the hook."""

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny, ToolPermissionContext

from scc.agents.hub import HubRuntime, build_options, render_hub_prompt
from scc.config import Settings
from scc.hooks import build_hooks
from scc.permissions import ApprovalBroker, ToolPolicy, auto_policy
from scc.runtime.options import RequestOptions
from scc.store.app_db import AppStore
from scc.tools._common import ToolContext
from scc.ui.controller import REPORT_COMMAND, report_mode
from tests.conftest import AS_OF


@pytest.fixture
def store(tmp_path):
    return AppStore(tmp_path / "app.sqlite")


def policy_with(store, mode):
    return ToolPolicy.build(
        session_id="s1", broker=ApprovalBroker(store, timeout_s=5), spoke_tools=[], hub_tools=[],
        gated_tools=[], describe=lambda t, i: "", options=RequestOptions(report=mode),
    )  # fmt: skip


def agent(spoke):
    return {"subagent_type": spoke, "prompt": "p"}


# --- enforcement ------------------------------------------------------------------------------


async def test_off_blocks_the_report_designer_only(store):
    policy = policy_with(store, "off")
    denied = await policy("Agent", agent("report_designer"), ToolPermissionContext())
    assert isinstance(denied, PermissionResultDeny) and "switched reports off" in denied.message
    allowed = await policy("Agent", agent("sales_analyst"), ToolPermissionContext())
    assert isinstance(allowed, PermissionResultAllow)
    assert allowed.updated_input["run_in_background"] is False  # still forced to the foreground


@pytest.mark.parametrize("mode", ["on", "auto"])
async def test_on_and_auto_allow_the_report_designer(store, mode):
    result = await policy_with(store, mode)(
        "Agent", agent("report_designer"), ToolPermissionContext()
    )
    assert isinstance(result, PermissionResultAllow)


# --- instruction (UserPromptSubmit hook) ------------------------------------------------------


def inject(store, options):
    hooks = build_hooks(store=store, session_id="s1", spoke_tools=[], sql_tool="x", max_rows=10,
                        options=options)  # fmt: skip
    return hooks["UserPromptSubmit"][0].hooks[0]


async def test_hook_blocks_per_mode_and_with_preferences(store):
    assert await inject(store, RequestOptions("auto"))({}, None, None) == {}
    on = (await inject(store, RequestOptions("on"))({}, None, None))["hookSpecificOutput"]
    assert "Report: ON" in on["additionalContext"]
    store.add_memory("Focus on Germany")
    off = (await inject(store, RequestOptions("off"))({}, None, None))["hookSpecificOutput"]
    context = off["additionalContext"]
    assert "Focus on Germany" in context and "Report: OFF" in context
    assert context.index("<seller_preferences>") < context.index("<request_options>")


def test_hook_reads_the_option_live(store):
    """The hook holds the SAME object the session updates before each question."""
    options = RequestOptions("off")
    hook = inject(store, options)
    options.report = "on"
    import asyncio

    out = asyncio.run(hook({}, None, None))
    assert "Report: ON" in out["hookSpecificOutput"]["additionalContext"]


# --- UI mapping, prompt, wiring -------------------------------------------------------------


def test_report_mode_from_the_button():
    assert report_mode(REPORT_COMMAND) == "on"
    assert report_mode(None) == "off" and report_mode("Other") == "off"


def test_hub_prompt_explains_the_button():
    text = render_hub_prompt(Settings(_env_file=None, as_of_date=AS_OF))
    assert "<request_options>" in text and "Report: OFF" in text and "$" not in text


@pytest.fixture
def runtime(retail_db, tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, llm_mode="mock")
    return HubRuntime(settings=settings, store=AppStore(tmp_path / "app.sqlite"),
                      tool_ctx=ToolContext(db_path=retail_db, as_of=AS_OF))  # fmt: skip


def test_build_options_shares_one_options_object(runtime):
    options = RequestOptions("off")
    sid = runtime.store.create_session()
    broker = ApprovalBroker(runtime.store, timeout_s=5)
    _, policy = build_options(runtime, session_id=sid, broker=broker, request_options=options)
    assert policy.options is options


# --- end to end on the mock LLM (real CLI, offline, $0) --------------------------------------


@pytest.mark.integration
async def test_button_on_builds_a_report_and_off_does_not(runtime):
    from scc.runtime.agent_session import AgentSession
    from scc.runtime.events import SpokeStarted

    async with AgentSession(runtime, on_approval=auto_policy(False, "t")) as s:
        on = [e async for e in s.ask("2011 revenue", report="on")]
        # The seller's words ask for a report, but the button is off: answer only.
        off = [e async for e in s.ask("2011 revenue with a report please", report="off")]

    started = lambda events: [e.agent for e in events if isinstance(e, SpokeStarted)]  # noqa: E731
    assert started(on) == ["sales_analyst", "report_designer"]
    assert started(off) == ["sales_analyst"]
    assert len(runtime.store.list_reports()) == 1  # only the "on" question made a report
