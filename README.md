# Scheduling agent with Conversation Relay
A patient appointment scheduling voice agent using Twilio Programmable Voice and Conversation Relay in Python/FastAPI.

How the agent is made conversational (turn controller, decision model, prompt, latency, tracing): [docs/conversational-voice-agent.md](docs/conversational-voice-agent.md). How it works in detail, configuration, debugging and open issues: [docs/reference.md](docs/reference.md).

![Appointments](docs/appointments.png)

## Prerequisites

Before getting started, here's what you'll need:
- A Twilio account.
- A Twilio [phone number](https://www.twilio.com/docs/phone-numbers). Twilio free trial gives you a small preloaded balance. Purchase a number as detailed [here](https://www.twilio.com/docs/usage/tutorials/how-to-use-your-free-trial-account#get-your-first-phone-number). 
- An API key for the LLM powering your scheduling agent. Eg. OpenAI
- SQLite as the scheduling backend for the demo featured in this blog.
- Python 3.13 or later installed
- A free [ngrok](https://ngrok.com/download) account

## Set up your Twilio Programmable Voice number
To get started, you'll need a Twilio phone number capable of handling incoming voice calls. Check [this tutorial](https://www.twilio.com/docs/usage/tutorials/how-to-use-your-free-trial-account#get-your-first-phone-number) on how to purchase your first number. 

## Set up your backend server
1. Clone this repo 
2. Navigate to the project directory
    ```sh 
    cd conv-relay-scheduling
    ```
3. Install dependencies
    ```sh
    pip install -r requirements.txt
    ```
4. Copy the sample environment file and configure the environment variables
    ```
    cp .env.example .env
    ```
5. If using the free version of ngrok, run the server on port 8000 and copy the url generated 
    ```
    ngrok http 8000
    ```

Once created, open .env in your code editor. You are required to set the following environment variables for the app to function properly
| Variable Name | Description | 
|-------------------|-----------------------------------------------------|
| `DOMAIN` | The domain of the forwarding URL of your ngrok tunnel initiated above in step 5  |
| `TWILIO_ACCOUNT_SID` | Your Twilio Account SID, which can be found in the Twilio Console.  |
| `TWILIO_AUTH_TOKEN` | Your Twilio Auth Token, which is also found in the Twilio Console. |
| `TWILIO_PHONE_NUMBER` | Twilio phone number to call into. Also used to send sms |
| `OPENAI_API_KEY` | Your OpenAI API Key |
| `OPENAI_MODEL` | Optional. Default `gpt-4o` |
| `db`| Optional. SQLite database name: `db=scheduling` uses `scheduling.db` (the default) |
| `TWILIO_FLEX_WORKFLOW_SID` | Optional. The Taskrouter Workflow SID, which is automatically provisioned with your Flex account. Used to enqueue inbound call with Flex agents. To find this, in the Twilio Console go to TaskRouter > Workspaces > Flex Task Assignment > Workflows |
| `TTS_VOICE` `TTS_LANGUAGE` | Optional. The voice and language chosen for the agent. Check docs for [available options](https://www.twilio.com/docs/voice/twiml/say/text-speech#available-voices-and-languages)  |
| `TRANSCRIPTION_PROVIDER` `SPEECHMODEL` `TRANSCRIPTION_LANGUAGE` | Optional. Speech-to-text; default Deepgram `flux`, which decides when the caller has finished speaking |
| `TURN_DETECTION` `EOT_THRESHOLD` `SPEECH_TIMEOUT` `IGNORE_BACKCHANNEL` `ECHO_PROMPT_FILTERING` | Optional. How Conversation Relay takes turns; see `.env.example` |
| `DECISION_PROVIDER`, `FILLER` and the turn-controller settings | Optional. A fast decision model (`none`, `clef` or `jev`), the filler on/off, and the controller's timers; see [docs/reference.md](docs/reference.md#9-configuration) |
| `OTEL_EXPORTER_ENDPOINT` | Optional. OpenTelemetry traces (OTLP/HTTP), e.g. Arize Phoenix at `http://localhost:6006/v1/traces`; empty = no tracing |

## Configure the Voice Webhook
This step tells Twilio where to send the call data when a patient dials your new number. This must point to the endpoint that will initiate the Conversation Relay session.
1. Navigate to **Phone Numbers > Manage > Active numbers**.
2. Click on the number you just purchased.
3. Scroll down to the **Voice** section.
4. Under **A CALL COMES IN**, select **Webhook** and configure it to point to your agent's TwiML-generating endpoint. For this example it is `[your_ngrok_url]/incoming-call`
5. Click **Save configuration**

| Field | Value | 
|-------------------|-----------------------------------------------------|
| **A CALL COMES IN** | Webhook  |
| **Webhook URL** | `[Your Public ngrok url]/incoming-call`  |
| **HTTP Method** | POST  |

## Configure Conversation Relay
Conversation Relay is the control plane that seamlessly connects Twilio Programmable Voice with your LLM agent via a WebSocket connection. It manages the audio stream, handling speech-to-text (STT) and text-to-speech (TTS), relays patient utterances to your agent, while also playing back your LLM responses back to the patient. Twilio requires all Conversation Relay endpoints to use a secure WebSocket connection `wss://`. This means your deployment must be running behind a server with a valid SSL/TLS certificate. The connection is initiated using TwiML (Twilio Markup Language) returned from the webhook endpoint configured above

In order to use Conversation relay, you need to navigate to the **Voice** section, select **General** under **Settings**, and turn on the **Predictive and Generative AI/ML Features Addendum**.

## TwiML for Conversation Relay
The api endpoint for `/incoming-call` is in [src/twilio/call_controller.py](src/twilio/call_controller.py). It returns the following TwiML to hand off the call to Conversation Relay. Some of the attributes are described below but check the [docs](https://www.twilio.com/docs/voice/twiml/connect/conversationrelay#conversationrelay-attributes) for other attributes supported by the `<ConversationRelay>` noun.

```python
connect = Connect(action=config.http_url + "/action")
relay = connect.conversation_relay(
    welcome_greeting="Hello. I am the scheduling assistant. How can I help you today?",
    url=config.ws_url,
    voice=config.tts_voice,
    language=config.tts_language,
    transcription_language=config.transcription_language,
    transcription_provider=config.transcription_provider,
    speech_model=config.speechModel,
    events="speaker-events tokens-played",
    dtmf_detection=True,
    interrupt_sensitivity="high",
    turn_detection=config.turn_detection,
    ignore_backchannel=config.ignore_backchannel,
    echo_prompt_filtering=config.echo_prompt_filtering,
)  # plus eot_threshold / speech_timeout when set
relay.parameter(name="welcome_greeting", value="Hello. I am the scheduling assistant. How can I help you today?")
```

The same settings (`_relay_attrs()`) are used when `/action` reconnects a dropped session (error 64105).

| Attribute | Description | 
|-------------------|-----------------------------------------------------|
| url | The publicly accessible WebSocket URL (wss://) for your LLM agent server where Twilio will send patient utterances, e.g. wss://[domain]/ws |
| welcomeGreeting | The initial message the agent speaks to the patient. Keep this concise to minimize early interruptions. |
| speechModel | `flux` (Deepgram Flux) decides when the caller has finished, so a pause doesn't split their sentence |
| interruptSensitivity | Always `high`: the caller can always stop the agent by talking |
| events | `speaker-events tokens-played`: who is speaking and what has been played, used by the turn controller and tracing |
| dtmfDetection | Keypad digits, used when speech recognition keeps failing |
| echoPromptFiltering | The agent's own voice picked up by the caller's mic isn't transcribed |


## The WebSocket Handshake
When Twilio receives the above TwiML, it initiates a WebSocket connection to your agent server. It sends a [setup message](https://www.twilio.com/docs/voice/conversationrelay/websocket-messages#setup-message) immediately after. Once connected, Conversation Relay begins streaming patient audio, transcribing it, and sending the text utterances to your agent server as JSON payloads via the WebSocket. Check the [documentation](https://www.twilio.com/docs/voice/conversationrelay/websocket-messages#getting-messages-from-twilio) for other messages expected from the Conversation Relay service.

## LLM scheduling agent
The agent receives patient utterances from Conversation Relay, decides how to respond, interacts with your scheduling db (SQLite), and speaks, invokes tools, or hands off to a human. It keeps conversation history for the duration of the call.

When the call starts, while the greeting plays, the server looks up the caller by phone number (patient record and appointments) and puts a plain-language summary in the system prompt, and opens the connections to the models.

A per-call **turn controller** ([src/orchestration/turn_controller.py](src/orchestration/turn_controller.py)) decides who speaks and when. When a message arrives from Conversation Relay:
1. The controller says a short filler ("Uh-huh.") and starts the LLM turn at once. An optional fast decision model is asked about the utterance at the same time (finished speaking? needs a lookup? answers the agent's question? transcript makes sense?), and the LLM's first output waits for its answer.
2. The LLM response is streamed token by token to Conversation Relay, so speech synthesis starts immediately.
3. If the LLM requests a tool call, the controller may say a short opener ("Let me check the schedule."), the tool runs server-side, the result goes back to the LLM, and this repeats until the LLM produces a final spoken reply, all within one patient turn.
4. The final text is sent with `last=true` to signal the end of the turn.
5. If the patient interrupts, streaming stops, and history keeps only what the patient actually heard; the next turn tells the LLM what was cut off.

The controller also merges sentence fragments, drops "okay"s while the agent is working, re-asks after silence, repairs unclear answers, holds bookings until the patient confirms, and sends SMS confirmations after the agent finishes speaking. The rules are listed in [docs/reference.md](docs/reference.md#5-turn-controller-rules).

## System Prompt and Tool Definitions
A [clear system prompt](https://github.com/dee-at-twilio/conv-relay-scheduling/blob/main/src/llm/system_prompt.py) is crucial for steering the LLM to act as a reliable scheduling agent.  

**Agent Prompt** (excerpt)
```
You are a friendly and professional scheduling assistant for Atlas Healthcare clinic. Today is {now}.
...
Guidelines:
- To look up a patient, you only need their name or phone number. Do not ask for date of birth or any other identifying information.
- Confirm key details (date, time, provider) before booking, rescheduling or cancelling, and wait for the caller to say yes.
- A missed appointment: say when it was, without blame, and offer to book a new one.
...
HOW YOU TALK
This is a phone call. Everything you write is spoken aloud.
- Keep each reply to one or two short sentences, then stop. Ask at most one question per reply.
- Never read out raw data from your tools, such as status values, IDs or field names. Say what it means.
...
HOW YOU LISTEN
- Respond to what the caller just said before moving the conversation on. If they asked a question, answer it first, even if the answer is "I don't know", then offer the next step.
...
HONESTY
- State only facts that come from your tools or from this prompt. If you don't know something, including why something happened, say so plainly.
...
WHAT YOU ALREADY KNOW ABOUT THE CALLER
- The caller is {name}, a registered patient (found from their phone number).
- Appointment with {provider} on {day} at {time}, {booked|missed} (...)
```

**Tool Definitions**

The agent needs access to [specific functions](https://github.com/dee-at-twilio/conv-relay-scheduling/blob/main/src/tools/registry.py) to interact with the scheduling system. Tools return plain meanings (for example, a past appointment that was never attended comes back as `missed`, not `booked`).

The following tools have been made available to the agent:
- `lookup_patient`, `register_patient`: find the caller by phone number (or name), or create a record for a new caller
- `get_patient_appointments`: the caller's booked and missed appointments
- `check_availability`: open 30-minute slots for a provider
- `schedule_appointment`, `reschedule_appointment`, `cancel_appointment`
- `send_sms`: confirmation SMS, sent after the agent finishes speaking
- `switch_language`: continue the call in Spanish, French or German

## Agent WebSocket Messages to Twilio
The agent communicates with Conversation Relay using a standardized JSON payload over the WebSocket. The types of messages the agent can send to Twilio are documented here.

## SQLite tables
The following tables [are created](https://github.com/dee-at-twilio/conv-relay-scheduling/blob/main/src/db/database.py) if they don’t exist:
- `patients`: id, name, phone (unique), email
- `providers`: id, name, specialty
- `appointments`: id, provider_id (→ providers), patient_id (→ patients), start_time, end_time, status, notes
- `intelligence_webhook_log`: used by the Conversation Intelligence webhook (`/webhook`)

For patient calls to work right, ensure you have entered provider names in the Provider table.

![Providers](docs/providers.png)

## Test

Start the server 
```
python3 -m uvicorn src.main:app --reload --port 8000
```
The app should now run on the above port and is ready to accept appointment scheduling calls.

Unit tests (standard library only):
```
python -m unittest discover -s tests -t .
```

## UI 

The NiceGUI pages are served on the same app under `/pages`: dashboard (`/pages/`), live calls (`/pages/calls`) and appointments (`/pages/appointments`).

![Live calls UI](docs/live-2.png)

![Live calls test with BlueJay](docs/live-calls-3.png)