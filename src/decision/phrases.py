"""Everything the controller says or instructs without the main LLM. Content only, no logic."""

# Openers never state facts: no dates, times, names or outcomes. Each is used at most once per call.
OPENERS = {
    "lookup": ("Let me pull that up.", "One moment while I look that up.", "Let me check on that for you."),
    "availability": ("Let me see what's open.", "Let me check the schedule.", "One moment while I check availability."),
    "change_booking": ("Sure, let me take care of that.", "Okay, one moment.", "Let me get that sorted for you."),
    "tool": ("One moment while I check.", "Let me check on that.", "Just a moment."),  # model started a tool call first
}
STILL_CHECKING = ("Still checking, thanks for waiting.", "Thanks for bearing with me, nearly there.")

SILENCE_REPROMPT = "Sorry, I didn't catch that. {question}"
SILENCE_REPROMPT_DEFAULT = "Sorry, I didn't catch that. Are you still there?"
SILENCE_NUDGE = "I'm having trouble hearing you. If you're there, please say something or press any key."
SILENCE_GOODBYE = "I'll let you go for now. Please call back anytime. Goodbye."

HANDOFF = "Let me transfer you to someone who can help. One moment."
REPLAY_PREFIX = "Sorry, as I was saying."
KEYPAD_PREFIX = "Keypad entry:"

# Repair ladder: the controller picks the strategy, the main model words it.
REPAIR_DIRECTIVES = {
    "readback": "The caller's last answer was unclear. Briefly say what you understood and ask a yes or no "
                "question to confirm it. Do not repeat your previous question word for word.",
    "choices": "The caller's answers are still unclear. Offer exactly two concrete options to choose from.",
    "keypad": "Understanding by voice is failing. If you need a number or a date, ask the caller to type it on "
              "their phone keypad followed by the pound key. Otherwise ask one short, simple question.",
}

# Tool results returned by the controller instead of running the tool
NEEDS_CONFIRMATION = ("Not done: the caller has not confirmed yet. Read back the day, time and provider, ask the "
                      "caller to confirm, and call this tool again only after they say yes.")
SENT_AFTER_SPEAKING = "Queued: it will be sent as soon as you finish speaking. Do not call it again."
