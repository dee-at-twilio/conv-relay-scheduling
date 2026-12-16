from pydantic_settings import BaseSettings, SettingsConfigDict


class AppConfig(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    domain: str  # bare domain, e.g. 9b81-136-226-166-181.ngrok-free.app

    twilio_account_sid: str
    twilio_auth_token: str
    twilio_phone_number: str
    twilio_flex_workflow_sid: str = ""
    forward_to_number: str = ""  # destination for /inbound-forward webhook

    openai_api_key: str
    openai_model: str = "gpt-4o"

    # Which agent this server runs (src/profiles.py); read at startup, so a change needs a restart
    agent_profile: str = "scheduling"  # "scheduling" | "car_finance"
    rules_first: bool = False  # the shared talking and listening rules before the agent's script (true) or after it
    # car_finance runtime values, set by hand for testing (their runtime would supply them per call)
    car_finance_direction: str = "inbound"  # "inbound" (they rang us) | "outbound" (we rang them)
    car_finance_handoff_available: bool = False  # inbound only: a live transfer is possible now (outbound always is)
    car_finance_licence_type: str = "Full UK Driving Licence"  # as stored; "" or "unknown" means none on file

    db: str = ""
    db_path: str = "scheduling.db"

    @property
    def resolved_db_path(self) -> str:
        return f"{self.db}.db" if self.db else self.db_path

    otel_exporter_endpoint: str = ""  # OTLP/HTTP traces URL, e.g. http://localhost:6006/v1/traces — tracing off if empty
    otel_service_name: str = "scheduling-agent"

    memory_store_sid: str = ""  # optional — payload's resolvedContext.memory.memoryStoreId wins if set

    tts_provider: str = "ElevenLabs"
    tts_voice: str = "lcMyyd2HUfFzxdCaC4Ta"
    tts_language: str = "en-US"
    transcription_provider: str = "Deepgram"
    transcription_language: str = "en-US"
    speechModel: str = "flux"  # Deepgram Flux decides when the caller's turn has ended, so pauses don't split it

    # How ConversationRelay takes turns (src/twilio/call_controller.py). Empty = Twilio's default.
    turn_detection: bool = False  # Twilio's turn model; Twilio ignores it with Flux, which has its own
    eot_threshold: str = ""  # 0.5–0.9: how sure the turn model must be that the caller finished (Twilio: 0.8)
    speech_timeout: str = ""  # ms (600–5000) or "auto"; with Flux, the longest silence before the turn ends (3000)
    ignore_backchannel: bool = False  # true: "yeah", "uh-huh", "okay" don't interrupt the agent (Twilio: false)
    echo_prompt_filtering: bool = True  # the agent's own voice picked up by the caller's mic isn't transcribed
    stt_hints: bool = True  # send the profile's `hints` (words to favour); not yet tried with Flux

    # Turn controller (src/orchestration/turn_controller.py)
    decision_provider: str = "none"  # "none" = no decision model (defaults everywhere) | "clef" | "jev"
    decision_url: str = ""  # Clef (Cloudflare Workers AI)
    decision_api_key: str = ""
    decision_model: str = "clef-flash"
    jev_url: str = "https://api.typesafe.ai/v1/systemone"  # Jev (TypeSafe)
    jev_api_key: str = ""
    jev_model: str = "jev-latest"
    # Off the critical path since 12-07 (the main model's first token takes ~1 s), so a long deadline costs nothing
    # on most turns. At 250 ms Jev was late by 7 ms on 12-15 14:51 and the turn lost its decision.
    decision_deadline_ms: int = 800
    decision_threshold: float = 0.8
    opener_last: bool = False  # True: opener plays as its own utterance; False: the reply flows on from it
    hold_ms: int = 400
    interrupt_recovery_ms: int = 3000
    silence_ms: int = 7000  # T13; 5000 until 12-14, when it spoke as a wary caller was about to answer
    still_checking_ms: int = 2500
    keypad_gap_ms: int = 2500
    filler: bool = True  # T0: a filler (phrases.FILLERS) the moment a caller prompt starts a turn

    @property
    def http_url(self) -> str:
        return f"https://{self.domain}"

    @property
    def ws_url(self) -> str:
        return f"wss://{self.domain}/ws"


config = AppConfig()
