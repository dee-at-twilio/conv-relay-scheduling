"""Mock tools for the car finance agent (AGENT_PROFILE=car_finance), so its conversation can be tested before the
real tools exist. Each logs its arguments (visible on the tool span) and returns success. Nothing is spoken for them,
and the call doesn't end or transfer: the caller hangs up to finish the test."""
from __future__ import annotations
import logging
from typing import Any

from src.models.session import SessionState
from src.models.tools import ToolResult
from src.tools.base import BaseTool, ToolRegistry

logger = logging.getLogger(__name__)

_MOCK_NOTE = "Mock tool: in the real call its line plays and the call {outcome}. Say nothing."


class _MockTool(BaseTool):
    _name: str
    _description: str
    _parameters: dict
    _outcome: str

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict:
        return self._parameters

    async def run(self, args: dict[str, Any], state: SessionState) -> ToolResult:
        logger.info("tool=%s (mock) callSid=%s args=%s", self.name, state.call_sid, args)
        return ToolResult(tool_name=self.name, success=True, data={"status": _MOCK_NOTE.format(outcome=self._outcome)})


class EndCallWithoutCallbackTool(_MockTool):
    _name = "end_call_without_callback"
    _description = "End the call with no callback. Its closing line is spoken for you; say nothing yourself."
    _parameters = {
        "type": "object",
        "properties": {
            "reason": {"type": "string",
                       "enum": ["not_interested", "do_not_contact", "will_get_in_touch", "declined_callback"]},
        },
        "required": ["reason"],
    }
    _outcome = "ends"


class HandoffTool(_MockTool):
    _name = "handoff"
    _description = ("Put the customer through to a live account manager. The transfer line is spoken for you; "
                    "say nothing yourself.")
    _parameters = {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Why they're being put through. Never spoken."},
            "vehicle_answer": {"type": "string", "description": "Buying or refinancing, as they said it, if known."},
            "licence_reply": {"type": "string",
                              "description": "Their licence reply as they said it, or 'not confirmed', if known."},
        },
        "required": ["reason"],
    }
    _outcome = "is transferred to an account manager"


class TransferToAgentTool(_MockTool):
    _name = "TransferToAgent"
    _description = ("Hand the call to another agent. book-callback-agent arranges a call back with an account "
                    "manager. The handover line is spoken for you; say nothing yourself.")
    _parameters = {
        "type": "object",
        "properties": {"targetAgent": {"type": "string", "enum": ["book-callback-agent"]}},
        "required": ["targetAgent"],
    }
    _outcome = "goes to the callback booking agent"


car_finance_registry = ToolRegistry()
car_finance_registry.register(EndCallWithoutCallbackTool())
car_finance_registry.register(HandoffTool())
car_finance_registry.register(TransferToAgentTool())
