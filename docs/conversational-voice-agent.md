# Making a phone AI agent conversational: architecture and lessons

Details for working on the code are in [reference.md](reference.md).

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

**Hiding latency beats removing it.** The moment the caller finishes, before either model has answered, it says a short filler ("Uh-huh.", "Okay." or "One moment.", in rotation). The filler can't be mistaken for an answer and has no effect on the turn: if the caller carries on talking, it simply stops and their words are merged. Then, if the decision model says the turn needs a lookup, it plays a short acknowledgement within about 150 ms. If the main model then starts a tool call without saying anything, the controller plays an opener ("Let me pull that up."). If there's 2.5 s of real dead air (no audio playing and nothing queued to play), it says "Still checking, thanks for waiting." once.

**Running the classifier in parallel.** We first ran the decision model before the main model, with a 250 ms deadline. That cost every turn ~150 ms and bought little. Now both start together, and only the main model's *first output* (its first words or tool call) waits for the decision. The decision arrives about 150 ms in and the first output about 1 s in, so in practice nothing waits. If the answer calls for something the main model's request doesn't know about, such as a repair instruction, that one round is restarted. Only those turns pay.

**Knowing the caller before they speak.** The caller's number is known when the call starts. While the greeting plays, the server looks up the patient and their appointments and puts a plain-language summary in the system prompt ("WHAT YOU ALREADY KNOW ABOUT THE CALLER"). Before this, the first real turn took three model rounds (look up patient, get appointments, answer), about 4 s of model time behind "One moment while I check." Now the agent answers in one round, about 1.8 s after the caller stops. It also stopped asking known callers for their name.

**Warm connections.** Every new TLS connection costs a handshake. At call start the server sends one small request to each model, so the first turn finds open connections. Idle connections are kept for two minutes: the HTTP client's default of 5 s is shorter than most gaps between turns, so without this almost every turn would open a new connection.

Four things the controller does with the decision only make sense before the agent says anything (turn_controller.py:357-388):

| Decision | Action | Why it has to come before the first words |
|---|---|---|
| `human`, or the end of the repair ladder (T5/T4) | "stop": say the hand-off line and drop the model's reply | Once the reply is playing, it can't be taken back |
| `complete` = no (T2) | Hold the output for `HOLD_MS` | Holding only helps if the agent hasn't started talking |
| `turn_need` = lookup / availability / change_booking (T5) | Speak an acknowledgement | It has to play before the answer |
| `clarity` = vague / misheard (T4) | "restart": run the round again with a repair directive | The request already running doesn't have the directive. If its words had already played, the restarted round would talk over them |

## 4. Turn-taking rules, as a good listener would behave

The controller applies 17 rules (T0–T16, listed in [reference.md](reference.md#5-turn-controller-rules)). Grouped by the human behaviour they copy:

### Let the caller finish
- **Fragments merge.** If the caller starts speaking again before the agent has said anything or called a tool, the running turn is cancelled and the two pieces of text are merged (T8). If the agent has already started, the new words queue and are answered next (T9).
- **Holding on an unfinished sentence.** If the decision model is confident the caller stopped mid-sentence ("I want to see…"), the agent's first words are held for 400 ms while the main model keeps working (T2). If the caller carries on, it merges.
- **When the caller keeps going anyway.** In one call, Flux ended the caller's turn at two pauses of 1.2–1.4 s. Each time the agent's reply was ready, the caller resumed before its audio started. ConversationRelay dropped the queued text, the controller dropped the unheard reply from history, and the agent answered all three pieces at the end. Nothing was said over the caller, but it was close: one reply was sent 0.47 s before the caller resumed. How long to wait before taking the turn is a trade-off between interrupting and slowness, and it's still open.

The model sees all of the caller's words. Whether they arrive as one merged message depends on when the continuation arrives (turn_controller.py:264-299):

| When the next piece arrives | Path | What the model sees |
|---|---|---|
| The turn hasn't spoken or used a tool yet. The filler doesn't count as speaking. | T8: cancel the turn, merge the two pieces, start again | One message holding both pieces |
| The turn has spoken but is still working | T9: queue the piece and run it after the turn | The first piece answered, then the queued pieces merged into one message |
| The turn has finished working (the usual case) | A new turn | Two caller messages in a row. The reply the caller didn't hear is removed from history, and the cut-off note lists it |

The model's text usually goes to Twilio about 1 s after the prompt, and the turn finishes working shortly after, long before the audio ends. A caller who resumes after 1.2–1.4 s therefore usually lands in the last row. Both splits on 12-09 went that way. Turn 4's reply still covered both pieces, because it had all the words, just not as one message.

### Being interrupted
- **Remember only what was heard (T10).** When the caller cuts in, ConversationRelay reports how much of the agent's reply was played. History keeps only that part of the reply; the rest goes into a note for the next turn. The caller's own words are always kept in full. So the model never thinks the caller heard something they didn't.
- **Tell the model what was cut off, then let the caller lead.** On the next turn, the model gets a note just before the caller's words: what they heard, what they didn't, and "Respond to what the caller says now. Repeat what they missed only if it still matters." Without the last sentence, the model treated the unheard part as a to-do and repeated it, ignoring a complaint the caller had just made.
- **Recover if they go quiet (T11).** If no prompt comes within 3 s of an interrupt, the agent restarts the cut-off sentence from its beginning ("Sorry, as I was saying…").
- **Don't stop for "okay" (T3).** If the caller says only "okay" or "mm-hm" while the agent is still working out its reply, the agent treats it as "I'm listening": it doesn't start a new turn, and the reply plays as normal. If the caller says "okay" after cutting the agent off, it isn't ignored. There it usually means "go on", so it goes to the main model with a note of what the caller missed.

### Silence and dead air
- **Caller silence (T13):** after 5 s, re-ask the last question; then a nudge ("If you're there, please say something or press any key."); then goodbye.
- **Agent dead air (T6, T7):** openers and "still checking", as above. Only true dead air counts. An early version counted from the last text sent, so "still checking" played while earlier audio was still playing, right before the answer.

### Repair
- **Vague answers in a row (T4):** read back what was understood, then offer two choices, then the keypad, then a person. Code picks the strategy and the main model words it, so it can't loop.
- **Misheard transcripts:** ConversationRelay gives no transcription confidence, so the decision model judges whether the text makes sense given what the agent just asked ("Tuesday at the bar" after "What time suits you?"). The agent checks rather than acts: "Did you say Tuesday at two?" A misheard turn always still reaches the main model. It's never dropped.

### Consequences
- **Confirm before changing anything (T14):** booking, rescheduling and cancelling are refused until the caller has clearly said yes. A "yes" that may be a transcription error doesn't count.
- **Don't hang up on a misheard word (T14):** a short reply straight after a question can be a word that sounds alike ("Are you looking to buy a car?" → "Bye."). The first attempt to end the call on such a reply is refused, with a note that it may be a mishearing. The main model then takes it as an answer, checks, or ends the call if the caller clearly meant it.
- **Side effects after speaking (T15):** the SMS confirmation is sent after the agent finishes talking, so it doesn't compete with the audio.
- **Hand-off (T5, T16):** on a request for a person, the end of the repair ladder, or too many tool rounds, the controller speaks the hand-off line and ends the session with hand-off data, once the line has played.

## 5. The prompt: how to talk, listen and be honest

The live prompt has three sections besides the domain rules. Each line exists because of something that went wrong on a call:

**How you talk.** Everything is spoken. One or two short sentences, at most one question. Everyday words, never raw data ("missed", not `status: booked`). Dates the way people say them ("Tuesday the 1st at 10"). Apologise at most once, no stock phrases. Don't say you're checking: the system does that when it's needed.

**How you listen.** Respond to what the caller just said before moving on, and answer their question first, even if the answer is "I don't know". "What?" means your last reply didn't land: say the main point in fewer words. "Yes" after an offer means do it. Hesitant replies ("okay… I don't know… fine") mean unsure or unhappy, not finished.

**Honesty.** Only facts from tools or the prompt. If you don't know, including *why* something happened, say so. Never promise something you have no tool for.

The last answer still has room to improve: a person would accept the complaint first ("I'm sorry you didn't get a reminder."). That rule is now in the prompt, but not yet tested on a call.

**Tools return meanings, not storage.** A past appointment still stored as `booked` is returned as `missed`. With that and one domain rule ("A missed appointment: say when it was, without blame, and offer to book a new one"), the agent went from "you had an appointment… would you like to reschedule?" to "That's okay. The appointment you missed was on Tuesday, December first, with Austin James. Would you like to schedule a new one?"

## 6. The fast decision model: what we learned

A small, fast classifier that answers typed questions in ~150 ms is appealing. You get answers before the main model has produced a token. In practice, here's what we found:

1. **Confident isn't correct.** Across our first calls with it, four of the seven confident answers that changed what the agent did were wrong. For example, it judged a finished sentence as unfinished because of a trailing comma in the transcript, which added an 800 ms pause. 
2. **On the critical path, it costs every turn.** At ~150 ms per turn, it bought nothing on most turns. Running it in parallel (section 3) removed the cost.
3. **It sees little.** To keep it fast, it gets only the agent's last message and the caller's words. It once called for a lookup when the data was already in the conversation.
4. **Never the only trigger for consequences.** Anything costly, such as a hand-off that can't be undone or an emergency message, needs a high threshold, a second signal, or the main model's agreement. 

## 7. What the transcript doesn't tell you

- **The first words of interrupting speech are often missing.** When the caller talks over the agent, the transcript often starts mid-sentence ("…supposed to, like, give me a call"). In one call, "why didn't you call me" became "But then once you're supposed to…", and the agent missed that it was a question.
- **Pauses split turns.** A caller pausing to think can produce three prompts for one thought (section 4).
- **There's no confidence score.** The only check on a wrong transcript is whether it makes sense in context.
- **Words that sound alike are swapped.** On their own, "buy" and "bye" sound the same, and "Bye." looks like a sensible reply to the decision model too. Only the question just asked shows what was meant.

These are reasons to keep history to what was heard, to tell the model about cut-offs, and to check rather than act when something doesn't fit.


