"""
The decision model's questions and the pure rules that turn answers and counters into actions.
No I/O, so every rule is unit-testable on its own.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from src.decision.client import Answer, Question

# ── questions (one request per final prompt) ────────────────────────────────

COMPLETE = Question("complete", "yes_no", "Has the caller finished what they wanted to say, rather than stopping mid-sentence?")
TURN_NEED = Question(
    "turn_need", "choice", "What must the scheduling agent do before it can reply to the caller?",
    ("answer_now", "lookup", "availability", "change_booking", "clarify", "human"),
)
RESPONSE = Question(
    "response", "choice", "How does the caller's message respond to the agent's last message?",
    ("answered", "confirmed", "declined", "asked_something_else", "unclear", "backchannel", "no_question_pending"),
)
HOT_PATH = [COMPLETE, TURN_NEED, RESPONSE]

OPENER_KINDS = {"lookup", "availability", "change_booking"}
CONFIRM_TOOLS = {"schedule_appointment", "reschedule_appointment", "cancel_appointment"}
AFTER_SPEAKING_TOOLS = {"send_sms"}
_RESETS_STREAK = {"answered", "confirmed", "declined", "asked_something_else", "no_question_pending"}


def build_state(agent_last: str, caller: str) -> dict[str, Any]:
    """Kept small on purpose: decision latency grows with payload size."""
    return {"agent_last_message": agent_last, "caller_message": caller}


@dataclass(frozen=True)
class TurnDecision:
    available: bool = False          # False: no answers (off, late or failed) → every field is its default
    incomplete: bool = False
    opener_kind: str | None = None
    wants_human: bool = False
    response: str | None = None      # None: unknown or below threshold

    @property
    def confirmed(self) -> bool | None:
        return None if self.response is None else self.response == "confirmed"


def decide(answers: dict[str, Answer] | None, threshold: float) -> TurnDecision:
    if not answers:
        return TurnDecision()

    def sure(qid: str) -> Any:
        a = answers.get(qid)
        return a.value if a is not None and a.p >= threshold else None

    need = sure("turn_need")
    return TurnDecision(
        available=True,
        incomplete=sure("complete") is False,
        opener_kind=need if need in OPENER_KINDS else None,
        wants_human=need == "human",
        response=sure("response"),
    )


def next_unclear_streak(streak: int, response: str | None) -> int:
    if response == "unclear":
        return streak + 1
    return 0 if response in _RESETS_STREAK else streak  # unknown / backchannel: no evidence either way


def repair_step(unclear_streak: int) -> str | None:
    """None: normal turn. Otherwise a key of phrases.REPAIR_DIRECTIVES, or "handoff"."""
    if unclear_streak >= 5:
        return "handoff"
    return {2: "readback", 3: "choices", 4: "keypad"}.get(unclear_streak)


def silence_step(silence_count: int) -> str:
    return {1: "reprompt", 2: "nudge"}.get(silence_count, "end")


def pick(options: tuple[str, ...], used: set[str]) -> str | None:
    """First phrase not yet used in this call; None once they're all used."""
    return next((o for o in options if o not in used), None)


# ── text helpers ────────────────────────────────────────────────────────────

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def last_question(text: str) -> str | None:
    questions = [s for s in _SENTENCE_END.split(text.strip()) if s.endswith("?")]
    return questions[-1] if questions else None


def heard_part(full: str, utterance: str | None) -> str:
    """The part of `full` (one agent message) the caller heard, given Twilio's utteranceUntilInterrupt,
    which can also include earlier text from the same utterance."""
    f, u = full.strip(), (utterance or "").strip()
    if not f or not u:
        return ""
    if f.startswith(u):
        return u
    i = u.find(f[:20])
    return u[i:] if i >= 0 else ""


def replay_text(full: str, heard: str) -> str:
    """Restart the sentence that was cut off, rather than resuming mid-word."""
    f = full.strip()
    starts = [m.end() for m in _SENTENCE_END.finditer(f[:len(heard)])]
    return f[starts[-1] if starts else 0:].strip()


def trace_attributes(answers: dict[str, Answer] | None, decision: TurnDecision) -> dict[str, Any]:
    attrs: dict[str, Any] = {"decision.available": decision.available}
    for qid, a in (answers or {}).items():
        attrs[f"decision.{qid}"] = str(a.value)
        attrs[f"decision.{qid}_p"] = a.p
    return attrs
