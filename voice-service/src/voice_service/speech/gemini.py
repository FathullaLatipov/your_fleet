"""Google Gemini as speech-to-text. https://ai.google.dev/gemini-api/docs/audio

One `generateContent` request per caller utterance: the WAV goes inline and the
model is asked for a verbatim transcript. An independent Uzbek benchmark
(github.com/avazibra/uzbek-stt-bench) had a Gemini Flash model well ahead of the
dedicated STT services, so it is worth comparing on our own recordings.
"""

import base64

import httpx

from voice_service.config import Settings

LANGUAGES = {"uz": "o'zbek", "ru": "rus", "en": "ingliz"}

PROMPT = """\
Bu audioda telefon suhbatidagi bitta gap bor. Asosiy til: {language}; unda rus
yoki inglizcha so'zlar ham aralashishi mumkin (MC, DOT, factoring, dispatch, truck).
Aytilgan gapni so'zma-so'z yozib ber: o'zbekchani lotin yozuvida, inglizcha
so'zlarni ingliz imlosida, raqamlarni aytilganidek so'z bilan. Faqat matnni
qaytar, izoh, qo'shtirnoq yoki tarjima qo'shma. Nutq bo'lmasa, hech narsa yozma.
"""


class GeminiError(RuntimeError):
    pass


def generation_config(model: str) -> dict:
    """Thinking off as far as the model allows: a live turn can't wait for it.

    With default thinking a 3 s utterance took 9-30 s to transcribe.
    """
    if model.startswith("gemini-3"):
        return {"thinkingConfig": {"thinkingLevel": "minimal"}}
    if model.startswith("gemini-2.5"):
        return {"thinkingConfig": {"thinkingBudget": 0}}
    return {}


def _client(settings: Settings, http: httpx.AsyncClient | None) -> httpx.AsyncClient:
    return http or httpx.AsyncClient(
        base_url=settings.gemini_api_url,
        timeout=httpx.Timeout(settings.gemini_timeout_s, connect=5.0),
    )


async def _generate(http: httpx.AsyncClient, settings: Settings, model: str, body: dict) -> str:
    """POST generateContent and return the answer text (thought parts dropped)."""
    try:
        resp = await http.post(
            f"/v1beta/models/{model}:generateContent",
            json=body,
            headers={"x-goog-api-key": settings.gemini_api_key or ""},
        )
    except httpx.TimeoutException as e:
        raise GeminiError(f"Gemini {model}: no answer in time") from e
    if resp.is_error:
        raise GeminiError(f"Gemini {model}: HTTP {resp.status_code} {resp.text[:200]}")
    candidates = resp.json().get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    return text.strip().strip('"').strip()


def _audio_part(wav: bytes) -> dict:
    return {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(wav).decode()}}


class GeminiSTT:
    """A general Gemini model prompted for a verbatim transcript (STT_PROVIDER=gemini)."""

    def __init__(
        self, settings: Settings, model: str | None = None, http: httpx.AsyncClient | None = None
    ) -> None:
        self._settings = settings
        self.model = model or settings.gemini_stt_model
        self._http = _client(settings, http)

    async def transcribe(self, wav: bytes, language: str) -> str:
        body = {
            "contents": [
                {
                    "parts": [
                        _audio_part(wav),
                        {"text": PROMPT.format(language=LANGUAGES.get(language, language))},
                    ]
                }
            ],
            "generationConfig": generation_config(self.model),
        }
        return await _generate(self._http, self._settings, self.model, body)


# BCP-47 hints for Gemini's transcription model and Azure.
LOCALES = {"uz": "uz-UZ", "en": "en-US", "ru": "ru-RU"}


class GeminiTranscribeSTT:
    """Gemini's dedicated transcription model (STT_PROVIDER=gemini-transcribe).

    https://ai.google.dev/gemini-api/docs/generate-content/transcribe
    `generationConfig.audioTranscriptionConfig` takes BCP-47 `languageCodes`
    (empty = auto-detect with code-switching), `customVocabulary` (up to 1,000
    terms, best under 100) and `mode` VERBATIM. Custom vocabulary can't be
    combined with diarization or word timestamps, so neither is requested.
    There is no thinking to turn off. Real-time use needs the separate
    `-live` model over the Live API WebSocket; this class is one request per
    utterance, like the other providers.
    """

    def __init__(
        self,
        settings: Settings,
        model: str | None = None,
        vocabulary: list[str] | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self.model = model or settings.gemini_transcribe_model
        self.vocabulary = vocabulary or []
        self._http = _client(settings, http)

    def request(self, wav: bytes, language: str) -> dict:
        config: dict = {"mode": "VERBATIM"}
        if language in LOCALES:
            config["languageCodes"] = [LOCALES[language]]
        if self.vocabulary:
            config["customVocabulary"] = self.vocabulary
        return {
            "contents": [{"parts": [_audio_part(wav)]}],
            "generationConfig": {"audioTranscriptionConfig": config},
        }

    async def transcribe(self, wav: bytes, language: str) -> str:
        return await _generate(self._http, self._settings, self.model, self.request(wav, language))
