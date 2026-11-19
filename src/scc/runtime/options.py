"""Per-request options the seller chooses in the UI (e.g. the "📊 Report" button).

One mutable object per chat session. ``AgentSession.ask(..., report=...)`` sets it before
each question, and two places read it:

  * the permission policy (``ToolPolicy``): with ``report="off"`` it DENIES starting the
    report_designer, so "answer only" is enforced in code, not just requested;
  * the UserPromptSubmit hook: it tells the hub what the seller chose
    (a ``<request_options>`` block next to ``<seller_preferences>``).

``"auto"`` (the terminal and API default) means: no instruction, the hub uses its judgement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ReportMode = Literal["on", "off", "auto"]


@dataclass
class RequestOptions:
    report: ReportMode = "auto"

    def context_block(self) -> str | None:
        """Text for the hub, or None in auto mode (nothing to say)."""
        if self.report == "on":
            return (
                "<request_options>\nReport: ON. The seller asked for a report with charts: "
                "start report_designer in the same turn as the answering specialist.\n"
                "</request_options>"
            )
        if self.report == "off":
            return (
                "<request_options>\nReport: OFF. The seller wants the answer only: do not "
                "start report_designer.\n</request_options>"
            )
        return None
