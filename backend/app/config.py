from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/yourfleet_dev"
    jwt_secret: str = "dev-only-insecure-secret"
    jwt_expires_minutes: int = 1440
    # Key for encrypting stored integration tokens (Samsara, …). Falls back to
    # jwt_secret when unset; set a dedicated value in production.
    integrations_secret: str = ""
    cors_origins: str = "http://localhost:3000"
    environment: str = "development"
    media_dir: str = "media"
    google_places_api_key: str = ""
    resend_api_key: str = ""
    email_from: str = "YourFleet <onboarding@resend.dev>"
    # SMTP sender (e.g. a Gmail address with an app password) — used instead
    # of Resend when configured. Fine for small installs.
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    frontend_url: str = "https://your-fleet.vercel.app"
    # Shared Telegram bot for driver PTI (one bot for all carriers; drivers
    # link with a per-company code). Create it in @BotFather.
    telegram_bot_token: str = ""
    telegram_bot_username: str = ""  # without @, for deep links (t.me/<username>)
    # Gemini vision for suggesting defects from inspection photos (optional).
    gemini_api_key: str = ""
    # Alias that Google keeps pointed at the current Flash-Lite model, so it
    # won't 404 like a pinned version does once that version is retired.
    gemini_model: str = "gemini-flash-lite-latest"
    # A PTI still "pending" after this long is expired to "fail": the TTL is for
    # a video inspection awaiting its clip, the stuck limit for everything else.
    pti_pending_ttl_hours: int = 3
    pti_pending_stuck_minutes: int = 30
    # Driver AI shop-calling. Master kill switch — while false the get-quotes /
    # driver-accept endpoints 404 and both UIs hide their triggers. Engine is
    # "mock" (realistic quotes, no real dialing) until the RingCentral voice
    # service lands (Phase 2). max_shops caps how many shops one request calls.
    shop_call_enabled: bool = False
    shop_call_engine: str = "mock"
    shop_call_max_shops: int = 5
    # Phase 2 (real calls). The Node voice-service endpoint + shared bearer token
    # (the softphone SIP creds live in the voice-service's own env, never here).
    # While shop_call_allowlist is non-empty only those E.164 numbers are dialed
    # (test-number-first rollout); empty disables the allowlist. calling_hours is
    # a local "HH:MM-HH:MM" window (empty = always). max_call_s caps one call.
    # Changing any of these needs an API restart (get_settings is lru_cached).
    voice_service_url: str = ""
    voice_service_token: str = ""
    shop_call_allowlist: str = ""
    shop_call_calling_hours: str = ""
    # IANA timezone the calling-hours window is interpreted in (containers run
    # UTC, so a naive clock would enforce the wrong real-world hours — TCPA).
    shop_call_timezone: str = "America/Chicago"
    shop_call_max_call_s: int = 180
    # Public base URL of THIS API, so the voice-service knows where to POST call
    # results. Required for the ringcentral engine: both the web and Telegram
    # paths fail closed (web → 503, Telegram → "not configured" notice) when
    # unset, rather than trusting a request Host header (SSRF / token-exfil).
    public_api_base: str = ""
    # "Sign in with RingCentral" (Profile → Integrations): each carrier connects
    # its OWN RingCentral; we read the SIP creds of their Existing Phone device
    # and their AI shop calls go out from their number. Needs a RingCentral
    # developer app (auth-code flow, server-side client secret, ReadAccounts).
    # redirect_uri empty → <frontend_url>/integrations/ringcentral/callback.
    ringcentral_client_id: str = ""
    ringcentral_client_secret: str = ""
    ringcentral_server_url: str = "https://platform.ringcentral.com"
    ringcentral_redirect_uri: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def shop_call_allowlist_set(self) -> set[str]:
        """Parsed allowlist: each entry stripped of spaces, dashes and parens,
        keeping a leading '+' and digits. Empty string → empty set (disabled)."""
        out: set[str] = set()
        for raw in self.shop_call_allowlist.split(","):
            cleaned = "".join(ch for ch in raw if ch.isdigit() or ch == "+")
            if cleaned:
                out.add(cleaned)
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()
