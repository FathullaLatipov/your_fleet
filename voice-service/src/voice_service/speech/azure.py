"""Azure AI Speech fast transcription as speech-to-text (STT_PROVIDER=azure).

https://learn.microsoft.com/azure/ai-services/speech-service/fast-transcription-create
POST {endpoint}/speechtotext/transcriptions:transcribe?api-version=2025-10-15,
multipart `audio` (the WAV) and `definition` (JSON: `locales`, optional
`phraseList.phrases`), key in `Ocp-Apim-Subscription-Key`. The answer's
`combinedPhrases[0].text` is the transcript.

Fast transcription is the only Azure mode whose language table lists uz-UZ
(en-US also has real-time). The phrase list needs api-version 2025-10-15 and is
documented for en-US; whether it changes uz-UZ results is for the benchmark to
show, not assumed.
"""

import asyncio
import json

import httpx

from voice_service.config import Settings
from voice_service.speech.gemini import LOCALES

RETRIES = 2  # extra attempts after HTTP 429 (rate limited); bounded, never endless


class AzureSpeechError(RuntimeError):
    pass


def endpoint(settings: Settings) -> str:
    if settings.azure_speech_endpoint:
        return settings.azure_speech_endpoint.rstrip("/")
    if settings.azure_speech_region:
        return f"https://{settings.azure_speech_region}.api.cognitive.microsoft.com"
    raise AzureSpeechError("Azure Speech: set AZURE_SPEECH_ENDPOINT or AZURE_SPEECH_REGION")


class AzureFastSTT:
    def __init__(
        self,
        settings: Settings,
        phrases: list[str] | None = None,
        http: httpx.AsyncClient | None = None,
        backoff_s: float = 1.0,
        retries: int = RETRIES,
    ) -> None:
        self._settings = settings
        self.phrases = phrases or []
        self._backoff_s = backoff_s
        self._retries = retries
        self._http = http or httpx.AsyncClient(
            base_url=endpoint(settings),
            timeout=httpx.Timeout(settings.azure_timeout_s, connect=5.0),
        )

    def definition(self, language: str) -> dict:
        definition: dict = {"locales": [LOCALES.get(language, language)]}
        if self.phrases:
            definition["phraseList"] = {"phrases": self.phrases}
        return definition

    async def transcribe(self, wav: bytes, language: str) -> str:
        url = "/speechtotext/transcriptions:transcribe"
        params = {"api-version": self._settings.azure_speech_api_version}
        headers = {"Ocp-Apim-Subscription-Key": self._settings.azure_speech_key or ""}
        definition = json.dumps(self.definition(language))
        for attempt in range(self._retries + 1):
            try:
                resp = await self._http.post(
                    url,
                    params=params,
                    headers=headers,
                    files={"audio": ("audio.wav", wav, "audio/wav")},
                    data={"definition": definition},
                )
            except httpx.TimeoutException as e:
                raise AzureSpeechError("Azure Speech: no answer in time") from e
            if resp.status_code == 429 and attempt < self._retries:
                retry_after = resp.headers.get("Retry-After", "")
                wait = float(retry_after) if retry_after.isdigit() else self._backoff_s * 2**attempt
                await asyncio.sleep(min(wait, 10.0))
                continue
            if resp.is_error:
                # The body explains what was rejected; it never echoes the key.
                raise AzureSpeechError(f"Azure Speech: HTTP {resp.status_code} {resp.text[:200]}")
            combined = resp.json().get("combinedPhrases") or []
            return " ".join(p.get("text", "") for p in combined).strip()
        raise AzureSpeechError("Azure Speech: HTTP 429, still rate limited")
