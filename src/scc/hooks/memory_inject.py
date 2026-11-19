"""UserPromptSubmit hook: add the seller's context to every prompt.

Two blocks, both optional:
  * ``<seller_preferences>``  saved preferences, read fresh from SQLite each time, so a
                              preference saved in one chat applies to the next message in every
                              chat;
  * ``<request_options>``     what the seller chose for THIS message in the UI (e.g. the
                              "📊 Report" button); see scc.runtime.options.

Output format (workshop lesson 3)::

    {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "..."}}

The context is added for that turn only; the seller's own message text is not changed.
"""

from __future__ import annotations

from typing import Any

from scc.runtime.options import RequestOptions
from scc.store.app_db import AppStore
from scc.tools.memory import render_memories


def make_context_inject(store: AppStore, options: RequestOptions | None = None):
    options = options or RequestOptions()

    async def context_inject(input_data: dict, tool_use_id: str | None, context: Any) -> dict:
        blocks = [b for b in (render_memories(store), options.context_block()) if b]
        if not blocks:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": "\n\n".join(blocks),
            }
        }

    return context_inject


# Old name, kept for readers of earlier milestones.
make_memory_inject = make_context_inject
