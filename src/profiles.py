"""Which agent this server runs (AGENT_PROFILE): its greeting, system prompt and tools. The turn controller, decision
model and the shared talking and listening rules (src/llm/conversation_rules.py) are the same for every agent."""
from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass

from src.config import config
from src.llm.car_finance_prompt import GREETING as CAR_FINANCE_GREETING, build_car_finance_prompt
from src.llm.system_prompt import build_system_prompt
from src.models.session import SessionState
from src.tools.base import ToolRegistry
from src.tools.car_finance_mocks import car_finance_registry
from src.tools.registry import tool_registry


@dataclass(frozen=True)
class AgentProfile:
    greeting: str
    tools: ToolRegistry
    build_prompt: Callable[[SessionState], str]  # rebuilt every LLM round
    lookup_caller: bool  # look the caller up while the greeting plays (load_caller_context)
    acknowledgements: bool = True  # T5 "Sorry for the delay." when a turn needs a lookup; off with nothing to look up
    hints: str = ""  # ConversationRelay `hints`: words speech recognition should favour (STT_HINTS turns them off)


PROFILES = {
    "scheduling": AgentProfile(
        greeting="Hello. I am the scheduling assistant. How can I help you today?",
        tools=tool_registry,
        build_prompt=lambda state: build_system_prompt(state.language, state.caller_context, config.rules_first),
        lookup_caller=True,
    ),
    "car_finance": AgentProfile(
        greeting=CAR_FINANCE_GREETING,
        tools=car_finance_registry,
        build_prompt=lambda state: build_car_finance_prompt(
            config.car_finance_direction, config.car_finance_handoff_available, config.car_finance_licence_type,
            config.rules_first),
        lookup_caller=False,
        # 12-14 12:47: "Sorry for the delay." straight after "When did I do that?", on Jev's scheduling labels
        acknowledgements=False,
        hints="buy a car, refinance, driving licence",  # 12-14 12:48: "buy" came through as "Bye."
    ),
}

profile = PROFILES[config.agent_profile]
