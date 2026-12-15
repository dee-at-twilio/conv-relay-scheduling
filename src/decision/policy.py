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

# About the text, not intent ("finished what they wanted to say" got confident wrong answers on complaints and
# trailing commas). Speech recognition marks pauses with "..." and keeps repeated words; neither means unfinished.
COMPLETE = Question(
    "complete", "yes_no",
    "Ignoring pauses written as '...', repeated words and fillers such as 'um', does the caller's message end with a "
    "complete sentence or question, rather than stopping partway through one, for example on 'and', 'the', "
    "'because' or a comma?",
)
TURN_NEED = Question(
    "turn_need", "choice", "What must the scheduling agent do before it can reply to the caller?",
    ("answer_now", "lookup", "availability", "change_booking", "clarify", "human"),
    (
        "The agent can reply straight away from what has been said, including asking the caller for a missing "
        "detail.",
        "The agent must look up the caller's records or appointments before it can answer, e.g. 'when is my "
        "appointment?', 'I think I missed it'.",
        "The agent must check which appointment times are free, e.g. the caller asked for a day or time.",
        "The caller asked the agent to book, move or cancel an appointment now.",
        "The agent can't act yet because it isn't clear what the caller wants, and must ask them.",
        "The caller asked to speak to a person, such as a human, a receptionist or staff.",
    ),
)
RESPONSE = Question(
    "response", "choice", "How does the caller's message respond to the agent's last message?",
    ("answered", "confirmed", "declined", "asked_something_else", "backchannel", "no_question_pending"),
    (
        "The agent asked a question and the caller answered it, e.g. gave a day, a time or a name.",
        "The agent asked the caller to approve something (a booking, a change or a cancellation) and the caller "
        "clearly said yes. Not if they hesitated, changed details or nothing was asked.",
        "The agent asked or offered something and the caller said no or turned it down.",
        "The caller set aside the agent's question or statement and asked or raised something different.",
        "Only a short listening word or sound such as 'okay', 'mm-hm', 'right' or 'yeah', with nothing else.",
        "The agent's last message didn't ask anything, and the caller said something new.",
    ),
)
# Every choice label has a description: sent as its criterion, so the model doesn't have to guess what a label means.
# Transcription goes wrong (background noise) and ConversationRelay gives no confidence, so whether the text makes
# sense in context is the only judge. Missing words don't matter if the meaning survives: that's "clear".
CLARITY = Question(
    "clarity", "choice", "Can the agent act on the caller's message, given what the agent last said?",
    ("clear", "vague", "misheard"),
    (
        "The message makes sense and the agent can act on it, even if it is unexpected, off-topic, "
        "or missing a few words.",
        "Real, sensible words, but it isn't clear what the caller wants or which option they mean, "
        "e.g. 'I don't know, maybe', 'whichever'.",
        "Looks like a speech-recognition error: words that don't fit what the agent just said "
        "(e.g. 'Tuesday at the bar' after 'What time suits you?'), a fragment whose meaning can't be "
        "worked out, or nonsense.",
    ),
)
HOT_PATH = [COMPLETE, TURN_NEED, RESPONSE, CLARITY]

OPENER_KINDS = {"lookup", "availability", "change_booking"}
CONFIRM_TOOLS = {"schedule_appointment", "reschedule_appointment", "cancel_appointment"}
AFTER_SPEAKING_TOOLS = {"send_sms"}
END_CALL_TOOLS = {"end_call_without_callback"}  # T14: refused once when the reply may be a mishearing
OWN_LINE_TOOLS = {"end_call_without_callback", "handoff", "TransferToAgent"}  # play their own line: no T6 opener
SHORT_REPLY_WORDS = 3
FITS_QUESTION = {"answered", "confirmed", "backchannel"}  # `response` labels that need no sound-alike check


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
    clarity: str | None = None       # clear | vague | misheard; None: unknown or below threshold

    @property
    def confirmed(self) -> bool | None:
        if self.clarity == "misheard":  # T14: a "yes" that may be a transcription error confirms nothing
            return False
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
        clarity=sure("clarity"),
    )


def next_streak(streak: int, clarity: str | None, counted: str) -> int:
    """Consecutive `counted` ("vague" or "misheard") answers. Only a confident "clear" resets the count;
    unknown or the other label is no evidence either way."""
    if clarity == counted:
        return streak + 1
    return 0 if clarity == "clear" else streak


def repair_step(vague_streak: int) -> str | None:
    """T4. None: normal turn. Otherwise a key of phrases.REPAIR_DIRECTIVES, or "handoff"."""
    if vague_streak >= 5:
        return "handoff"
    return {2: "readback", 3: "choices", 4: "keypad"}.get(vague_streak)


def misheard_step(misheard_streak: int) -> str | None:
    """Acts from the first misheard turn: acting on a wrong transcript is the risk. A key of phrases.MISHEARD_DIRECTIVES."""
    if misheard_streak <= 0:
        return None
    return {1: "check", 2: "noisy"}.get(misheard_streak, "offer_person")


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


_WORD = re.compile(r"[A-Za-z0-9']+")


def unheard_part(full: str, heard: str) -> str:
    """The rest of `full` after the part the caller heard. Counts words rather than matching characters, because
    Twilio's utteranceUntilInterrupt can differ in spacing and punctuation ("10:00 AM.If you")."""
    remaining = len(_WORD.findall(heard))
    tokens = full.split()
    for i, token in enumerate(tokens):
        if remaining <= 0:
            return " ".join(tokens[i:])
        remaining -= len(_WORD.findall(token))
    return ""


def may_be_misheard_answer(agent_last: str, caller: str) -> bool:
    """A short reply straight after an open question: speech recognition may have swapped a word that sounds alike
    (12-14 12:47: "buy a car, or refinance?" → "Bye.", and the model ended the call)."""
    return agent_last.rstrip().endswith("?") and len(_WORD.findall(caller)) <= SHORT_REPLY_WORDS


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
