"""Everything the controller says or instructs without the main LLM. Content only, no logic."""

# Said the moment a caller prompt starts a turn, before either model has answered (T0). Pure pause fillers, separate
# from the decision model's phrases below. Rotated in order, so never the same twice in a row; not limited per call.
FILLERS = ("Umm", "Okay.", "Right.", "I see.", "Got it.", "Thanks.", "All right.", "Sure.", "Mm-hmm.")
# Sent to the main model after the caller's words when a T0 filler was spoken: fillers aren't in history, and a
# general rule in the system prompt didn't stop a second one (12-15 13:57: "Right. Great.", copying the script's
# example).
FILLER_NOTE = ("You have already said \"{filler}\" in reply to this, so carry straight on from it. Don't start with "
               "another acknowledgement such as \"Great\", \"I see\" or \"Thanks for that\".")

# Openers never state facts: no dates, times, names or outcomes. Each is used at most once per call.
# Spoken as soon as the decision model says the turn needs a lookup or booking change (T5), before the main model
# has decided whether to call a tool, so they must be true either way: no promise of a lookup.
ACKNOWLEDGEMENTS = ("Sorry for the delay.", "Thanks for waiting.")
# Spoken when the main model actually starts a tool call (T6), by the kind the decision model gave, else "tool".
OPENERS = {
    "lookup": ("One moment while I look that up.", "Let me check on that for you."),
    "availability": ("Let me see what's open.", "Let me check the schedule.", "One moment while I check availability."),
    "change_booking": ("Sure, let me take care of that.", "Okay, one moment.", "Let me get that sorted for you."),
    "tool": ("One moment while I check.", "Let me check on that.", "Just a moment."),  # model started a tool call first
}
STILL_CHECKING = ("Still checking, thanks for waiting.", "Thanks for bearing with me, nearly there.")

# Nothing was said, so nothing to "not catch" (12-14 12:06: "Sorry, I didn't catch that" after silence)
SILENCE_REPROMPT = "{question}"
SILENCE_REPROMPT_DEFAULT = "Are you still there?"
SILENCE_NUDGE = "I'm having trouble hearing you. If you're there, please say something or press any key."
SILENCE_GOODBYE = "I'll let you go for now. Please call back anytime. Goodbye."

HANDOFF = "Let me transfer you to someone who can help. One moment."
REPLAY_PREFIX = "Sorry, as I was saying."

# For the main model on the caller's next turn after cutting the agent off. The last sentence stops the model treating
# the unheard part as a to-do and ignoring what the caller said (2026-12-04 17:39 call). "Was interrupted", not "the
# caller cut off": background sound interrupts too, and the model should judge whether it meant anything (12-08 15:40).
# The rest overrides prompts that assume a line played in full (12-15 14:50: the greeting was cut before "in principle.
# Have you got a minute?", the prompt said the welcome told them, and the model skipped both, consent included).
_CUT_OFF_RESPOND = (" Respond to what the caller says now. What they didn't hear hasn't been said, even if your "
                    "instructions say it has. If they still need it, say it in a few words. If it asked them "
                    "something, their reply doesn't answer it: ask it again.")
CUT_OFF_NOTE = ('Your previous reply was interrupted. The caller heard: "{heard}". They did not hear: "{unheard}".'
                + _CUT_OFF_RESPOND)
CUT_OFF_NOTE_NOTHING_HEARD = ('Your previous reply was interrupted before the caller heard any of it: "{unheard}".'
                              + _CUT_OFF_RESPOND)
KEYPAD_PREFIX = "Keypad entry:"

# Repair ladder: the controller picks the strategy, the main model words it.
REPAIR_DIRECTIVES = {
    "readback": "The caller's last answer was unclear. Briefly say what you understood and ask a yes or no "
                "question to confirm it. Do not repeat your previous question word for word.",
    "choices": "The caller's answers are still unclear. Offer exactly two concrete options to choose from.",
    "keypad": "Understanding by voice is failing. If you need a number or a date, ask the caller to type it on "
              "their phone keypad followed by the pound key. Otherwise ask one short, simple question.",
}

# The caller's words may have been transcribed wrongly (clarity = misheard). Check, never drop: the turn still goes to
# the main model, which has the whole conversation to make a best guess.
MISHEARD_DIRECTIVES = {
    # 12-14 12:48: "Grow I... what?" got "could you say that again?", but the caller hadn't understood the agent
    "check": "The transcript of the caller's words may be wrong, for example because of background noise. If they "
             "seem not to have heard or understood you, for example they said \"what?\", say your question again in "
             "fewer, simpler words. Otherwise, if you can guess what they meant, check it with one short yes or no "
             "question, or ask them to say it again. Don't act on it yet.",
    "noisy": "The line may be noisy. Briefly say you're having trouble hearing and ask them to say it again in a few "
             "words. If you need a number or a date, ask them to type it on their phone keypad followed by the pound key.",
    "offer_person": "You still can't make out what the caller is saying. Offer to transfer them to a person.",
}

# Tool results returned by the controller instead of running the tool
NEEDS_CONFIRMATION = ("Not done: the caller has not confirmed yet. Read back the day, time and provider, ask the "
                      "caller to confirm, and call this tool again only after they say yes.")
SENT_AFTER_SPEAKING = "Queued: it will be sent as soon as you finish speaking. Do not call it again."
CHECK_BEFORE_ENDING = ("Not done: the caller's reply was short and came straight after your question, so speech "
                       "recognition may have swapped a word that sounds alike (\"bye\" for \"buy\", \"to\" for "
                       "\"two\"). If it could be an answer to your question, check that answer first, in a few words "
                       "(\"Buy a car, is that right?\"). Call this tool again only if they clearly meant to end the "
                       "call, for example they turned down your offer or asked you to stop.")
# T14, before the model replies: a short reply to a question that the decision model doesn't say answers it.
# 12-15 11:48: "buy" → "Bye." again, and the model offered a call back (no tool call, so the gate above never saw it).
# 12-15 13:58: "full" → "Four." after "full UK licence, is that right?", and the model asked a third time: a check
# is only worth it when the reply could be a real goodbye or refusal.
SOUND_ALIKE_CHECK = ("The caller's reply is short and came straight after your question. If it answers your "
                     "question, carry on as usual. If it doesn't fit, speech recognition may have swapped a word "
                     "that sounds alike (\"bye\" for \"buy\", \"four\" for \"full\", \"to\" for \"two\"). If it "
                     "could be a goodbye or a refusal, check the answer it sounds like first, in a few words "
                     "(\"Buy a car, is that right?\"), and end the call, offer a call back or pass them on only if "
                     "their reply clearly answers your question that way. Otherwise, if it sounds like a word from "
                     "your question, take it as that answer and carry on without asking again.")
