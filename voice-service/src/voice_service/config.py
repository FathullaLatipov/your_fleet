"""Settings, read from environment variables (or a local, gitignored `.env`).

Every external credential is optional: a missing key switches that part of the
pipeline to a mock, so the project runs and its tests pass with no secrets.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    company_name: str = "WolfCity Finance"

    # Shared bearer for both directions: backend -> /calls and result callback.
    voice_service_token: str = ""
    # Per-call WAVs are written to <recordings_dir>/<call_id>.wav (deleted on objection).
    recordings_dir: str = "recordings"
    # Node edge endpoint that places the RingCentral call.
    edge_dial_url: str = ""
    # CALL_LANGUAGE, not LANGUAGE: gettext shells set LANGUAGE (e.g. "en_US:en").
    language: Literal["uz", "en", "ru"] = Field("uz", validation_alias="call_language")

    # Claude. Passed to the SDK explicitly, so a key that lives only in .env works too.
    anthropic_api_key: str | None = None
    # Sonnet: fluent Uzbek at about half Opus's latency; Haiku's Uzbek was too broken.
    # Which model family runs the conversation: claude or gemini. Each has its own
    # model setting, so switching is one env line (LLM_PROVIDER) and a restart.
    llm_provider: Literal["claude", "gemini"] = "claude"
    llm_model: str = "claude-sonnet-5-5"
    # LLM_PROVIDER=gemini: the model and its thinking config (Gemini 3 takes
    # {"thinkingLevel": "minimal"|"low"|...}, some models {"thinkingBudget": 0};
    # {} sends none).
    gemini_llm_model: str = "gemini-3.8-flash"
    gemini_llm_thinking: dict = {"thinkingBudget": 0}
    # Live phone turns need short answers fast; post-call QA can think longer.
    llm_effort: str = "low"
    # "off": no thinking before the answer (the API calls it "between_tools");
    # "default" leaves it to the model. For latency tests.
    llm_thinking: Literal["default", "off"] = "default"
    qa_model: str = "claude-opus-5-5"
    qa_effort: str = "high"

    # VoiceLab by Aisha (Uzbek STT/TTS). https://docs.voicelab.uz
    # Key from voicelab.uz with TTS Access, STT Access and Voices Read (starts with vlk_).
    voicelab_api_key: str | None = None
    voicelab_api_url: str = "https://api.voicelab.uz"
    # Empty: the first voice VoiceLab lists for the call language.
    voicelab_voice_id: str | None = None
    # Voice per call language, as JSON: {"en": "voice_...", "ru": "voice_..."}.
    # Wins over VOICELAB_VOICE_ID, so leads in another language get a native voice.
    voicelab_voice_ids: dict[str, str] = {}

    # "first_then_rest": the first sentence of a reply is spoken at once and the
    # rest in one TTS request; "sentence": one request per sentence.
    tts_chunks: str = "first_then_rest"

    # `call-agent talk` plays the agent at telephone quality (8 kHz mu-law), as a
    # caller hears it. False plays VoiceLab's full-band audio, to tell the two apart.
    talk_phone_quality: bool = True

    # Who transcribes the caller (speech output stays VoiceLab):
    #   voicelab           VoiceLab realtime STT (default)
    #   gemini-transcribe  Gemini's dedicated transcription model
    #   gemini             a Gemini Flash model prompted for a verbatim transcript
    #   azure              Azure AI Speech fast transcription
    stt_provider: Literal["voicelab", "gemini", "gemini-transcribe", "azure"] = "voicelab"
    # Domain terms that STT providers with vocabulary biasing may favour, as JSON:
    # ["factoring", "QuickBooks", ...]. Empty: the built-in trucking/accounting list.
    # Only terms we are sure of; company names are never guessed.
    stt_vocabulary: list[str] = []
    # Google Gemini. Key from aistudio.google.com.
    gemini_api_key: str | None = None
    gemini_api_url: str = "https://generativelanguage.googleapis.com"
    # STT_PROVIDER=gemini: a general model asked for a transcript.
    gemini_stt_model: str = "gemini-3.6-flash"
    # STT_PROVIDER=gemini-transcribe: the dedicated transcription model.
    gemini_transcribe_model: str = "gemini-3.5-transcribe"
    gemini_timeout_s: float = 15.0
    # True only when the Gemini key's project has paid billing on. The free tier may
    # use requests to improve Google's models, so the STT benchmark never sends
    # real callers' audio to Gemini without it.
    gemini_paid_billing: bool = False

    # Azure AI Speech, fast transcription (the only Azure mode that lists uz-UZ).
    # AZURE_SPEECH_ENDPOINT is the resource URL, e.g.
    # https://<resource>.cognitiveservices.azure.com; without it the regional
    # https://<AZURE_SPEECH_REGION>.api.cognitive.microsoft.com is used.
    azure_speech_key: str | None = None
    azure_speech_region: str | None = None
    azure_speech_endpoint: str | None = None
    azure_speech_api_version: str = "2025-10-15"
    azure_timeout_s: float = 20.0
    # Azure TTS voice per language (browser lab). Neural voices from the voices list.
    azure_tts_voices: dict[str, str] = {
        "uz": "uz-UZ-MadinaNeural",
        "en": "en-US-JennyNeural",
    }
    # Browser lab (`call-agent lab`): one session ends after this many seconds.
    lab_session_s: int = 300
    # Live lab: silence (ms) after which Azure closes an utterance and Claude answers.
    lab_silence_ms: int = 600
    # Live lab voice: "gemini" (Gemini TTS, streamed) or "azure" (Azure neural TTS).
    lab_tts_provider: Literal["gemini", "azure", "elevenlabs", "voicelab"] = "gemini"
    # Live lab / phone caller transcription: azure (streaming), elevenlabs (Scribe
    # realtime, streaming, on ELEVENLABS_API_KEY) or voicelab (cut into utterances).
    lab_stt_provider: Literal["azure", "voicelab", "elevenlabs"] = "azure"
    # Per-language override of lab_stt_provider (env as JSON). VoiceLab is tuned for
    # Uzbek and garbles English on phone audio ("thirty trucks" -> "Sharky trucks").
    # English is ElevenLabs since 2026-12-25 (no Azure account any more).
    stt_by_language: dict[str, Literal["azure", "voicelab", "elevenlabs"]] = {
        "en": "elevenlabs"
    }
    # Gemini TTS for the lab: model, prebuilt voice, optional delivery style.
    gemini_tts_model: str = "gemini-3.8-flash-tts"
    gemini_tts_voice: str = "Kore"
    gemini_tts_style: str = ""
    # ElevenLabs TTS (LAB_TTS_PROVIDER=elevenlabs). Uzbek: eleven_v4 / eleven_v4_turbo.
    elevenlabs_api_key: str | None = None
    # A second ElevenLabs account's key. A voice the first account doesn't have
    # (voice_not_found) is retried with this one, so voices from both accounts work.
    elevenlabs_api_key_2: str | None = None
    elevenlabs_model: str = "eleven_v4_turbo"
    # ElevenLabs Scribe realtime STT (STT_BY_LANGUAGE / LAB_STT_PROVIDER = elevenlabs).
    # Same ELEVENLABS_API_KEY; it needs the Speech to Text permission.
    elevenlabs_stt_model: str = "scribe_v2_realtime"
    elevenlabs_stt_url: str = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
    elevenlabs_voice_id: str = ""  # empty: the first of elevenlabs_voices
    # Voices the lab page offers (name -> voice id); shared-library voices work by id.
    elevenlabs_voices: dict[str, str] = {
        "Rina": "ycbyWsnf4hqZgdpKHqiU",
        # Uzbek voices Wolf picked for the voice test (2026-10-19).
        "Gulnoza": "6Fkh9WgMXOqBcOWxX91f",  # female
        "Dilnoza": "O72h9AUwisM6Zj4He72B",  # female
        "Sardor": "UjuEL3hLLUaDED9iW4Yb",  # male
        "Nadia": "gedzfqL7OGdPbwm0ynTP",
        "Hope": "OYTbf65OHHFELVut7v2H",  # young American, natural and calm
        "Alexandra": "kdmDKE6EkgrWrrykO9Qt",  # young American, conversational
        "Ivanna": "yM93hbw8Qtvdma2wCnJG",  # young American, casual
        "Jessie": "uYXf8XasLslADfZ2MB4u",  # young American, bubbly ("Hope - Bubbly" in library)
        "Chrissy": "3eIAPRQVsX0VrSFmqoTf",  # young American, animated, quick
        "Sami": "O4cGUVdAocn0z4EpQ9yF",  # young American, confident, conversational
        "Eryn": "DXFkLCBUTmvXpp2QwZjA",  # added by Wolf (2026-10-21)
        "Siren": "eXpIbVcVbLo8ZJQDlDnl",  # added by Wolf (2026-10-21)
        "Samara": "19STyYD15bswVz51nqLf",  # added by Wolf (2026-10-21)
        "Ivy": "MClEFoImJXBTgLwdLI5n",  # added by Wolf (2026-10-21)
        "Ivanna2": "gE0owC0H9C8SzfDyIUtB",  # added by Wolf (2026-10-21); not the older "Ivanna"
        "Vanessa": "8DzKSPdgEQPaK5vKG0Rs",  # added by Wolf (2026-10-21)
        "Briella": "6u6JbqKdaQy89ENzLSju",  # added by Wolf (2026-10-21)
        "David": "y1adqrqs4jNaANXsIZnD",  # male, added by Wolf (2026-10-21)
        "Mark": "UgBBYS2sOqTuMpoF3BR0",  # male, added by Wolf (2026-10-21)
        "Sarah": "IOspUYZhsxM7rkW1GxP2",  # added by Wolf (2026-10-21)
        "Nolan": "R9EZoy8pXSL8Yh4yxiew",  # male, upbeat library voice, added 2026-12-21, English default
    }
    # The page preselects this voice per language (Russian voices sound accented in English).
    elevenlabs_default_voice: dict[str, str] = {"uz": "Rina", "en": "Nolan"}
    # Optional per-request voice settings, e.g. {"stability": 0.6, "speed": 1.0}.
    elevenlabs_voice_settings: dict = {}
    # The agent's voice on phone calls, per call language (env as JSON); unlisted
    # languages use ElevenLabs. VoiceLab is tuned for Uzbek; its voice is
    # VOICELAB_VOICE_IDS / VOICELAB_VOICE_ID. A VoiceLab line that fails before any audio
    # is spoken by ElevenLabs instead (when its key is set).
    phone_tts_by_language: dict[str, Literal["elevenlabs", "voicelab"]] = {"uz": "voicelab"}
    # Optional sampling pins for Gemini TTS (unset: the API's own defaults).
    gemini_tts_temperature: float | None = None
    gemini_tts_seed: int | None = None
    # Live lab: after a turn's first sentence, join sentences until this many
    # characters before each TTS request (0: one request per sentence).
    lab_tts_merge_chars: int = 0
    # Live lab: a short phrase played right after the caller stops, before Claude's
    # answer (empty: off). Synthesized once per session and reused.
    lab_filler: str = ""

    # Local faster-whisper, benchmark only (no API). It runs in its own virtual
    # environment: WHISPER_PYTHON is that environment's python (default
    # .venv-whisper). Multilingual models only (small, medium, large-v3...), never .en.
    whisper_python: str | None = None
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    # Where models are downloaded; empty: the Hugging Face cache in your home folder.
    whisper_download_root: str | None = None
    whisper_load_timeout_s: float = 900.0
    whisper_timeout_s: float = 300.0

    # Twilio (US numbers, Media Streams over WebSocket)
    # Who carries the calls. SignalWire speaks Twilio's API (cXML, Media Streams): the
    # TWILIO_* keys then hold the SignalWire Project ID, API token and number.
    telephony_provider: Literal["twilio", "signalwire"] = "twilio"
    # SignalWire only: the Space host (e.g. wolfcity.signalwire.com) and the webhook
    # Signing Key (API page), which signs requests instead of the API token.
    signalwire_space: str | None = None
    signalwire_signing_key: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_from_number: str | None = None
    # The numbers calls may go to while CALLS_ALLOWLIST_ONLY is on, comma-separated
    # (phones or sip: addresses). `call-agent phone-call` dials the first one.
    twilio_test_to: str | None = None
    # Phone test: the call is hung up after this many seconds.
    phone_max_call_s: int = 420
    # A short acknowledgement ("Got it.") only when the model is slow: not started its
    # reply this long after the transcript arrived, and not on two turns in a row.
    # 0 turns it off. At 1200 ms "Ha." / "Xo'p." played on half the turns and sounded
    # like agreeing; now only a slow model (it once took 11 s, and the caller said "alo"
    # twice) gets a "Bir soniya.".
    phone_filler_ms: int = 3500
    # The caller paused mid-sentence (trailing comma, "...ki", no full stop): wait this
    # long for the rest before answering, longer while they are still heard talking
    # (up to three times this). 0 answers every pause at once.
    phone_unfinished_hold_ms: int = 1200
    # Quiet this long ends the caller's turn on a phone call (the STT's own pause
    # detection). At 0.6 s, as the web lab uses, a hesitant shop hand was cut into
    # pieces ("The office.", "So, yeah.") that the agent answered one by one, talking
    # over them (test call 3, 2026-12-24). Costs this much more wait before each reply.
    phone_silence_ms: int = 1200
    # VoiceLab STT (no partial transcripts): the caller talking this long over the agent
    # (two or three words) stops it. A lone "ha" or "xo'p" is shorter. 0 turns it off.
    # 600 without the level check below stopped the agent on noise and echo (9 times in
    # 15 turns); 900 with it let short answers go unheard. Any real words over the agent
    # stop it anyway once transcribed.
    phone_barge_in_ms: int = 700
    # ...and only when that speech is at least this share of the caller's usual level, so
    # quieter sound (someone beside them, the cab, the echo) does not stop it. 0: any level.
    phone_barge_in_level: float = 0.5
    # The agent's voice on the phone line, louder by this factor (peaks are softly
    # limited, not clipped). 1.0 leaves the TTS level as it is. 1.4 was too loud and
    # sounded garbled on a test call (2026-10-19): the voices already come near full
    # scale, so the limiter squashed them.
    phone_voice_gain: float = 1.0
    # Public https URL of this service, e.g. an ngrok tunnel during development.
    public_base_url: str | None = None

    # Kommo CRM. Long-lived token from a private Kommo integration.
    kommo_subdomain: str | None = None
    kommo_access_token: str | None = None
    # Write call results (a note, callback tasks) back into Kommo. Off until Wolf turns
    # it on: reading from Kommo (the board's import) works without it.
    kommo_write_back: bool = False
    # Lead custom field (checkbox) that records prior written consent to AI calls.
    kommo_consent_field_id: int | None = None
    # Pipeline stage IDs the agent moves leads into.
    kommo_status_warm_id: int | None = None
    kommo_status_hot_id: int | None = None
    # Lead custom fields the agent fills directly, as JSON: {"company_name": 123, ...}.
    # Keys are save_lead_info fields; `call-agent kommo-fields` lists the IDs.
    kommo_lead_fields: dict[str, int] = {}
    # Lead custom field with the language to call in (uz / en / ru, or a label
    # such as "English" or "O'zbek"). Empty or unrecognised: CALL_LANGUAGE.
    kommo_language_field_id: int | None = None

    # Protects POST /calls/outbound.
    api_token: str | None = None

    # Turn detection on the caller's audio.
    vad_energy_threshold: int = 500
    vad_silence_ms: int = 700
    vad_min_speech_ms: int = 200

    def for_language(self, language: str | None) -> "Settings":
        """These settings for one call in `language` (None keeps CALL_LANGUAGE)."""
        if not language or language == self.language:
            return self
        return self.model_copy(update={"language": language})

    @property
    def test_numbers(self) -> list[str]:
        return [n.strip() for n in (self.twilio_test_to or "").split(",") if n.strip()]

    @property
    def llm_enabled(self) -> bool:
        if self.llm_provider == "gemini":
            return bool(self.gemini_api_key)
        return bool(self.anthropic_api_key)

    @property
    def active_llm_model(self) -> str:
        """The model that answers calls (for cost and logs)."""
        return self.gemini_llm_model if self.llm_provider == "gemini" else self.llm_model

    @property
    def voicelab_enabled(self) -> bool:
        return bool(self.voicelab_api_key)

    @property
    def azure_speech_enabled(self) -> bool:
        return bool(
            self.azure_speech_key and (self.azure_speech_endpoint or self.azure_speech_region)
        )

    @property
    def twilio_enabled(self) -> bool:
        keys = bool(self.twilio_account_sid and self.twilio_auth_token and self.twilio_from_number)
        if self.telephony_provider == "signalwire":
            return keys and bool(self.signalwire_space)
        return keys

    @property
    def webhook_signing_key(self) -> str | None:
        """What signs incoming webhooks: Twilio's auth token or SignalWire's signing key."""
        if self.telephony_provider == "signalwire":
            return self.signalwire_signing_key
        return self.twilio_auth_token

    @property
    def telephony_api(self) -> str:
        if self.telephony_provider == "signalwire":
            return f"https://{self.signalwire_space}/api/laml/2010-04-01"
        return "https://api.twilio.com/2010-04-01"

    @property
    def kommo_enabled(self) -> bool:
        return bool(self.kommo_subdomain and self.kommo_access_token)


def effort_config(model: str, effort: str) -> dict[str, str]:
    """`output_config` effort, omitted for models that reject it (Haiku answers 400)."""
    return {} if model.startswith("claude-haiku") else {"effort": effort}


@lru_cache
def get_settings() -> Settings:
    return Settings()
