# Making a phone AI agent conversational: architecture and lessons

Status: living document, first version 2026-12-07. It describes the system as built and tested so far, and it will change as testing continues. Details for working on the code are in [reference.md](reference.md).

## 1. The problem

A voice agent can understand every word and still be unpleasant to talk to. In our early test calls of a clinic scheduling agent, the agent knew the answers. What went wrong was the conversation:

- **It talked over the caller, or answered half a sentence.** Speech recognition ended the caller's turn at a pause, and the agent replied to a fragment.
- **It ignored what the caller said.** A caller asked "why didn't anybody call me?", and the agent finished its previous sentence and offered to reschedule.
- **It read out data.** "It appears to be marked as 'booked'."
- **It talked too long.** Replies of up to 14 seconds; the caller cut off four of seven.
- **It left dead air**, or covered it with "Let me check… one moment, please" while an answer that was already ready waited behind the filler.
- **It tried to close the call too early.** A resigned "okay… fine" got "Have a great day!" while the caller's problem was still unsolved.

None of these is a language-model intelligence problem. They're problems of turn-taking, timing, context and tone. This document describes the architecture we built to fix them and what we learned along the way.

**The test we apply to every behaviour:** what would a good human listener do? A good receptionist lets you finish and says "mm, okay" while looking something up. They answer your question before moving on, and admit when they don't know. They keep it short, and they don't hang up on you while you're still upset.

## 2. Architecture

```
 Caller (phone)
     │  audio
     ▼
 Twilio ConversationRelay ─── speech-to-text (Deepgram Flux, with end-of-turn detection)
     │                    ─── text-to-speech (streamed, interruptible)
     │  WebSocket: prompt / interrupt / info / dtmf  ⇅  text tokens
     ▼
 Our server
  ├─ Turn controller (code) ── decides who speaks and when: rules T0–T16, timers, counters
  ├─ Decision model (fast classifier) ── answers typed questions about each caller message
  ├─ Main model (gpt-4o) ── understands the caller, calls tools, words every reply
  ├─ Tools ── patient records, appointments, availability, booking, SMS
  └─ Tracing ── one span per call, turn, model request, tool call and audio segment
```

ConversationRelay handles the audio. It transcribes the caller, decides when they've finished speaking (with the Flux model), sends us the text, plays our text as speech as fast as we stream it, and stops playback the moment the caller talks over it (`interruptSensitivity` high). We get text events, not audio.

### Who owns what

| Part | Owns | Never does |
|---|---|---|
| **Turn controller (code)** | Who speaks and when; anything that needs a clock, state across turns, counting, cancellation, ordering, or a guaranteed fixed phrase | Understand language |
| **Decision model** | Fast typed answers about the caller's message: finished or not, what the turn needs, how it answers the agent, whether the transcript makes sense | Speak; be the only trigger for anything with consequences |
| **Main model** | Understanding, tool use, wording, tone, honesty | Decide turn-taking; announce that it's checking |
| **Tools** | Facts, returned as plain meanings | Return raw storage values |

**Why code owns turn-taking.** Turn-taking needs a clock (silence, holds, dead air), memory across events (what was heard before an interrupt, how many unclear answers in a row), and the ability to cancel and merge work. A model that sees one message at a time can't hold any of that, and its probabilities still need thresholds that someone has to own.

**Why there's no fast talker.** We first tried a fast model and a slow model on every turn. Both produced a response, and the turn controller decided which to send to ConversationRelay, taking whichever came first. It didn't help latency. In testing, the two generators also repeated each other on the same turn ("Sure, let me check." then "Sure! Let me check that for you."). So the only fast model left is a classifier (section 6), and the main model writes every reply. The controller's own words are fixed phrases that state no facts ("Thanks for waiting.", "Let me check the schedule."). They're added to the conversation history so the main model knows they were said. The one exception is the filler said the moment the caller finishes ("Uh-huh."): it carries no content, so it's left out of history (section 3).

## 3. Anatomy of a turn

From the latest test call, the caller's fourth turn (times in seconds):

| t | Event |
|---|---|
| 0.000 | Flux decides the caller has finished; ConversationRelay sends the final prompt |
| 0.002 | The controller starts the main model and the decision model **at the same time** |
| 0.157 | The decision model answers (nothing to act on this time) |
| 0.953 | The main model's first words: sent to ConversationRelay token by token |
| 1.142 | The caller hears the first audio |

The caller waited 1.1 s. The latency budget:

| Stage | Typical | Notes |
|---|---|---|
| End of turn (Flux) | built in | Flux decides from the audio when the caller is done; without it, ConversationRelay sends a prompt at the first pause |
| Decision model | 120–200 ms | Runs in parallel, so the caller doesn't wait for it |
| Main model, first token | 0.8–1.5 s | The biggest share; one extra tool round adds about 1 s |
| Text to first audio | 0.2–1.0 s | On the platform side |
| **Caller's wait** | **1.1–1.9 s** | End of caller speech to first agent audio, latest calls |

**Hiding latency beats removing it.** A person looking something up says "okay" or "let me check" straight away. The controller does the same. The moment the caller finishes, before either model has answered, it says a short filler ("Uh-huh.", "Okay." or "One moment.", in rotation). The filler can't be mistaken for an answer and has no effect on the turn: if the caller carries on talking, it simply stops and their words are merged. This was added after the calls described here and hasn't been tested on a call yet. Then, if the decision model says the turn needs a lookup, it plays a short acknowledgement within about 150 ms. If the main model then starts a tool call without saying anything, the controller plays an opener ("Let me pull that up."). If there's 2.5 s of real dead air (no audio playing and nothing queued to play), it says "Still checking, thanks for waiting." once.

**Running the classifier in parallel.** We first ran the decision model before the main model, with a 250 ms deadline. That cost every turn ~150 ms and bought little. Now both start together, and only the main model's *first output* (its first words or tool call) waits for the decision. The decision arrives about 150 ms in and the first output about 1 s in, so in practice nothing waits. If the answer calls for something the main model's request doesn't know about, such as a repair instruction, that one round is restarted. Only those turns pay.

**Knowing the caller before they speak.** The caller's number is known when the call starts. While the greeting plays, the server looks up the patient and their appointments and puts a plain-language summary in the system prompt ("WHAT YOU ALREADY KNOW ABOUT THE CALLER"). Before this, the first real turn took three model rounds (look up patient, get appointments, answer), about 4 s of model time behind "One moment while I check." Now the agent answers in one round, about 1.8 s after the caller stops. It also stopped asking known callers for their name.

**Warm connections.** Every new TLS connection costs a handshake. At call start the server sends one small request to each model, so the first turn finds open connections. Idle connections are kept for two minutes: the HTTP client's default of 5 s is shorter than most gaps between turns, so without this almost every turn would open a new connection.

## 4. Turn-taking rules, as a good listener would behave

The controller applies 17 rules (T0–T16, listed in [reference.md](reference.md#5-turn-controller-rules)). Grouped by the human behaviour they copy:

### Let the caller finish
- **Fragments merge.** If the caller starts speaking again before the agent has said anything or called a tool, the running turn is cancelled and the two pieces of text are merged (T8). If the agent has already started, the new words queue and are answered next (T9).
- **Holding on an unfinished sentence.** If the decision model is confident the caller stopped mid-sentence ("I want to see…"), the agent's first words are held for 400 ms while the main model keeps working (T2). If the caller carries on, it merges.
- **When the caller keeps going anyway.** In one call, Flux ended the caller's turn at two pauses of 1.2–1.4 s. Each time the agent's reply was ready, the caller resumed before its audio started. ConversationRelay dropped the queued text, the controller dropped the unheard reply from history, and the agent answered all three pieces at the end. Nothing was said over the caller, but it was close: one reply was sent 0.47 s before the caller resumed. How long to wait before taking the turn is a trade-off between interrupting and slowness, and it's still open.

### Being interrupted
- **Remember only what was heard (T10).** When the caller cuts in, ConversationRelay reports what was played up to that point. History keeps only that part, so the model never thinks the caller heard something they didn't.
- **Tell the model what was cut off, then let the caller lead.** On the next turn, the model gets a note just before the caller's words: what they heard, what they didn't, and "Respond to what the caller says now. Repeat what they missed only if it still matters." Without the last sentence, the model treated the unheard part as a to-do and repeated it, ignoring a complaint the caller had just made.
- **Recover if they go quiet (T11).** If no prompt comes within 3 s of an interrupt, the agent restarts the cut-off sentence from its beginning ("Sorry, as I was saying…").
- **Don't stop for "okay" (T3).** While the agent is still working on an answer, a lone "okay" or "mm-hm" is dropped instead of starting a new turn. After an interruption it isn't dropped: there it means "go on".

### Silence and dead air
- **Caller silence (T13):** after 5 s, re-ask the last question; then a nudge ("If you're there, please say something or press any key."); then goodbye.
- **Agent dead air (T6, T7):** openers and "still checking", as above. Only true dead air counts. An early version counted from the last text sent, so "still checking" played while earlier audio was still playing, right before the answer.

### Repair
- **Vague answers in a row (T4):** read back what was understood, then offer two choices, then the keypad, then a person. Code picks the strategy and the main model words it, so it can't loop.
- **Misheard transcripts:** ConversationRelay gives no transcription confidence, so the decision model judges whether the text makes sense given what the agent just asked ("Tuesday at the bar" after "What time suits you?"). The agent checks rather than acts: "Did you say Tuesday at two?" A misheard turn always still reaches the main model. It's never dropped.

### Consequences
- **Confirm before changing anything (T14):** booking, rescheduling and cancelling are refused until the caller has clearly said yes. A "yes" that may be a transcription error doesn't count.
- **Side effects after speaking (T15):** the SMS confirmation is sent after the agent finishes talking, so it doesn't compete with the audio.
- **Hand-off (T5, T16):** on a request for a person, the end of the repair ladder, or too many tool rounds, the controller speaks the hand-off line and ends the session with hand-off data, once the line has played.

## 5. The prompt: how to talk, listen and be honest

Most of the improvement in the later test calls came from the prompt and the data, not from models or timing. The live prompt has three sections besides the domain rules. Each line exists because of something that went wrong on a call:

**How you talk.** Everything is spoken. One or two short sentences, at most one question. Everyday words, never raw data ("missed", not `status: booked`). Dates the way people say them ("Tuesday the 1st at 10"). Apologise at most once, no stock phrases. Don't say you're checking: the system does that when it's needed.

**How you listen.** Respond to what the caller just said before moving on, and answer their question first, even if the answer is "I don't know". "What?" means your last reply didn't land: say the main point in fewer words. "Yes" after an offer means do it. Hesitant replies ("okay… I don't know… fine") mean unsure or unhappy, not finished.

**Honesty.** Only facts from tools or the prompt. If you don't know, including *why* something happened, say so. Never promise something you have no tool for.

The same complaint on three test calls, as the rules were added (the caller's words as transcribed):

| Prompt had | Caller | Agent |
|---|---|---|
| Neither section | "But then once you're supposed to, like, give me a call and let me know," (the start, "why didn't you call me", was lost) | "I see that you did have an appointment on December 1st at 10:00 AM. Would you like to reschedule it?" |
| How you listen, Honesty | "Why why didn't anybody call me? I don't think I received any any call telling me or a message reminding me that I had an appointment." | "I'm sorry to hear that. While I don't have information regarding call reminders, I can help you reschedule if you'd like. Would you like to find a new time for your appointment?" (10 s) |
| All three | "Why didn't I get a call to tell me that something went wrong?" | "I'm not able to see if reminders or calls were sent for your appointment. Would you like to schedule a new appointment with Austin James?" |

The last answer still has room to improve: a person would accept the complaint first ("I'm sorry you didn't get a reminder."). That rule is designed but not yet live.

**Tools return meanings, not storage.** A past appointment still stored as `booked` is returned as `missed`. With that and one domain rule ("A missed appointment: say when it was, without blame, and offer to book a new one"), the agent went from "you had an appointment… would you like to reschedule?" to "That's okay. The appointment you missed was on Tuesday, December first, with Austin James. Would you like to schedule a new one?"

## 6. The fast decision model: what we learned

A small, fast classifier that answers typed questions in ~150 ms is appealing. You get answers before the main model has produced a token. In practice, here's what we found:

1. **Confident isn't correct.** Across our first calls with it, four of the seven confident answers that changed what the agent did were wrong. For example, it judged a finished sentence as unfinished because of a trailing comma in the transcript, which added an 800 ms pause. Part of this was our fault: two of the questions sent each label as its own description ("answer now"), so the model had to guess what the labels meant. Every label now has a plain description with examples.
2. **On the critical path, it costs every turn.** At ~150 ms per turn, it bought nothing on most turns. Running it in parallel (section 3) removed the cost.
3. **It sees little.** To keep it fast, it gets only the agent's last message and the caller's words. It once called for a lookup when the data was already in the conversation.
4. **Never the only trigger for consequences.** Anything costly, such as a hand-off that can't be undone or an emergency message, needs a high threshold, a second signal, or the main model's agreement. With the decision model off, the agent must still behave correctly through the prompt alone.
5. **Where it earns its place:** things that must happen before the main model can speak (an instant acknowledgement), or a cheap second opinion on a consequential action (a noisy "yes" before a booking).

The next step is to measure, not argue: replay past calls through the new question wording, and compare calls with the decision model on and off.

## 7. What the transcript doesn't tell you

- **The first words of interrupting speech are often missing.** When the caller talks over the agent, the transcript often starts mid-sentence ("…supposed to, like, give me a call"). In one call, "why didn't you call me" became "But then once you're supposed to…", and the agent missed that it was a question.
- **Pauses split turns.** A caller pausing to think can produce three prompts for one thought (section 4).
- **There's no confidence score.** The only check on a wrong transcript is whether it makes sense in context.

These are reasons to keep history to what was heard, to tell the model about cut-offs, and to check rather than act when something doesn't fit.

## 8. Observability

You can't tune a conversation you can't see. Every call is traced with OpenTelemetry (viewed in Arize Phoenix):

- **Spans:** a `call` span with every raw ConversationRelay event; a `turn` span per caller prompt; under each turn, `llm` and `tool` spans, the decision-model request, `tts · first audio`, `agent speaking` segments and silences.
- **On every turn:** `latency.caller_wait_ms` (end of caller speech to first agent audio), `latency.llm_ms`, `latency.tts_ms`, what was sent, what was heard, what history kept, the cut-off note, and the controller's action (hold, opener, handoff, dropped_backchannel).
- **On every decision:** each answer and its probability, whether it arrived in time, and what the controller did with it.

Most of the findings in this document came from reading one call's trace turn by turn, next to what the caller actually heard.

## 9. Lessons so far

1. **Judge by a good human listener**, not by response accuracy.
2. **Separate the jobs.** Code owns timing, state and what gets sent to the caller; one model writes the replies; a fast model only gives hints.
3. **Hide latency first, then remove it.** Acknowledge at once; do work while the greeting plays; keep connections warm; run classifiers in parallel.
4. **Keep history honest.** Only what the caller heard counts as said.
5. **Most wins came from the prompt and the data:** short replies, answering the question first, admitting what you don't know, and tools that return meanings.
6. **Treat fast-model confidence as a hint**, and measure it before acting on it.
7. **Trace everything.** Each fix in this document started with a turn where the trace showed what the caller heard and why.

## 10. Open questions

- **When to take the turn.** How long to wait after a pause (Flux's end-of-turn threshold and maximum silence) without making the agent feel slow.
- **Whether the decision model pays for itself.** Compare calls with it on and off, and replay past calls through the new question wording.
- **Accepting complaints gracefully.** One acknowledgement before the facts and the next step.
- **Mid-speech backchannels** ("mm-hm" while the caller talks). ConversationRelay doesn't expose the caller's partial speech, so there's nothing to time them from yet.
- **Identity before details.** With the caller looked up at call start, the agent can mention the caller's appointments before they've said who they are.
- **A reusable framework.** Separate the generic parts (core prompt, controller rules, decision questions) from each application's profile and tools ([reference.md](reference.md#14-proposed-not-built) §14).
