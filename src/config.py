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
    speechModel: str = "flux"
    interrupt_sensitivity: str = ""  # ConversationRelay interruptSensitivity; unset = Twilio default

    # Turn controller (src/orchestration/turn_controller.py)
    decision_provider: str = "none"  # "none" = no decision model (defaults everywhere) | "clef"
    decision_url: str = ""
    decision_api_key: str = ""
    decision_model: str = "clef-flash"
    decision_deadline_ms: int = 120
    decision_threshold: float = 0.8
    opener_last: bool = False  # True: opener plays as its own utterance; False: the reply flows on from it
    hold_ms: int = 800
    interrupt_recovery_ms: int = 3000
    silence_ms: int = 5000
    still_checking_ms: int = 2500
    keypad_gap_ms: int = 2500

    @property
    def http_url(self) -> str:
        return f"https://{self.domain}"

    @property
    def ws_url(self) -> str:
        return f"wss://{self.domain}/ws"


config = AppConfig()
