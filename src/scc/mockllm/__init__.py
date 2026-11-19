"""A mock of the Anthropic Messages API, for developing and testing at $0.

With ``SCC_LLM_MODE=mock`` the bundled Claude Code CLI is pointed at this local server
(``ANTHROPIC_BASE_URL``) instead of api.anthropic.com. Everything else is real: the CLI, the
permission policy, hooks, MCP tools, the database, reports, approvals and the UI. Only the
model's replies are scripted, by ``brain.reply``:

    hub, first step     -> start specialists chosen by keywords (or a purchase order)
    specialist, first   -> call its main tool with sensible parameters
    after tool results  -> an answer built from the REAL tool results

So the numbers shown in mock mode are real; the wording is canned. Use live mode for
anything that depends on the model's judgement (evals, prompt changes).
"""
