"""Azure AI Speech text-to-speech over REST, for the browser lab.

https://learn.microsoft.com/azure/ai-services/speech-service/rest-text-to-speech
POST https://<region>.tts.speech.microsoft.com/cognitiveservices/v1 with SSML,
key in `Ocp-Apim-Subscription-Key`, `X-Microsoft-OutputFormat` picks a WAV
format. One request per line and no retries: a failure is shown, not hidden.
"""

from xml.sax.saxutils import escape

import httpx

from voice_service.config import Settings
from voice_service.speech.gemini import LOCALES

OUTPUT_FORMAT = "riff-24khz-16bit-mono-pcm"
STREAM_FORMAT = "raw-24khz-16bit-mono-pcm"
STREAM_RATE = 24000


class AzureTTSError(RuntimeError):
    pass


def tts_url(settings: Settings) -> str:
    if not settings.azure_speech_region:
        raise AzureTTSError("Azure TTS needs AZURE_SPEECH_REGION (e.g. eastus)")
    return f"https://{settings.azure_speech_region}.tts.speech.microsoft.com/cognitiveservices/v1"


class AzureTTS:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._url = tts_url(settings)
        # Keep the TLS connection for the whole lab session: with httpx's default 5 s
        # keep-alive, a reply that came after a pause paid ~0.6 s for a new handshake.
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.azure_timeout_s, connect=5.0),
            limits=httpx.Limits(keepalive_expiry=max(30.0, float(settings.lab_session_s))),
        )

    def voice(self, language: str) -> str:
        return (
            self._settings.azure_tts_voices.get(language) or self._settings.azure_tts_voices["uz"]
        )

    def ssml(self, text: str, language: str) -> str:
        locale = LOCALES.get(language, language)
        return (
            f'<speak version="1.0" xml:lang="{locale}">'
            f'<voice name="{self.voice(language)}">{escape(text)}</voice></speak>'
        )

    def _headers(self, output_format: str) -> dict:
        return {
            "Ocp-Apim-Subscription-Key": self._settings.azure_speech_key or "",
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": output_format,
            "User-Agent": "call-agent-lab",
        }

    async def synthesize(self, text: str, language: str) -> bytes:
        try:
            resp = await self._http.post(
                self._url,
                content=self.ssml(text, language).encode("utf-8"),
                headers=self._headers(OUTPUT_FORMAT),
            )
        except httpx.TimeoutException as e:
            raise AzureTTSError("Azure TTS: no answer in time") from e
        if resp.is_error:
            raise AzureTTSError(f"Azure TTS: HTTP {resp.status_code} {resp.text[:200]}")
        return resp.content

    async def stream(self, text: str, language: str):
        """Raw 24 kHz mono PCM16 chunks as Azure produces them (no WAV header).

        The same client (and its kept-alive connection) serves every line of a
        session, so only the first line pays for the TLS handshake.
        """
        try:
            async with self._http.stream(
                "POST",
                self._url,
                content=self.ssml(text, language).encode("utf-8"),
                headers=self._headers(STREAM_FORMAT),
            ) as resp:
                if resp.is_error:
                    body = (await resp.aread())[:200].decode("utf-8", "replace")
                    raise AzureTTSError(f"Azure TTS: HTTP {resp.status_code} {body}")
                async for chunk in resp.aiter_bytes(4800):  # 100 ms at 24 kHz
                    yield chunk
        except httpx.TimeoutException as e:
            raise AzureTTSError("Azure TTS: no answer in time") from e

    async def aclose(self) -> None:
        await self._http.aclose()
