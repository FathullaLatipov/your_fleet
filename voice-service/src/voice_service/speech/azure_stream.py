"""Azure Speech SDK continuous recognition fed from a push stream (browser lab).

The browser sends 16 kHz mono PCM16 as it is recorded; the SDK keeps one
connection to Azure for the whole session and reports partial and final
results. A final ("recognized") comes once the speaker has been silent for
`silence_ms` (Speech_SegmentationSilenceTimeoutMs). uz-UZ and en-US both
worked with continuous recognition on our key (uz-UZ isn't listed for real-time
in Azure's language table, so watch it). The phrase list goes through
PhraseListGrammar.

SDK callbacks run on SDK threads; they are handed to the event loop.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from voice_service.config import Settings
from voice_service.speech.gemini import LOCALES

TICKS_PER_S = 10_000_000  # SDK offsets and durations are in 100 ns ticks


@dataclass
class Final:
    text: str
    # seconds from the start of the audio stream
    speech_start_s: float
    speech_end_s: float
    # How loud against the caller's usual level (VoiceLab only; None: not known yet).
    # Someone talking near the caller comes out well under 1.0.
    level: float | None = None


class AzureStreamError(RuntimeError):
    pass


class AzureStreamingSTT:
    def __init__(
        self,
        settings: Settings,
        language: str,
        on_final: Callable[[Final], None],
        on_partial: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        phrases: list[str] | None = None,
        silence_ms: int = 600,
    ) -> None:
        try:
            import azure.cognitiveservices.speech as speechsdk
        except ImportError as e:
            raise AzureStreamError('Azure Speech SDK: uv pip install -e ".[azure]"') from e
        self._sdk = speechsdk
        self._loop = asyncio.get_running_loop()
        config = speechsdk.SpeechConfig(
            subscription=settings.azure_speech_key, region=settings.azure_speech_region
        )
        config.speech_recognition_language = LOCALES.get(language, language)
        config.set_property(
            speechsdk.PropertyId.Speech_SegmentationSilenceTimeoutMs, str(int(silence_ms))
        )
        fmt = speechsdk.audio.AudioStreamFormat(
            samples_per_second=16000, bits_per_sample=16, channels=1
        )
        self._push = speechsdk.audio.PushAudioInputStream(stream_format=fmt)
        self._recognizer = speechsdk.SpeechRecognizer(
            speech_config=config, audio_config=speechsdk.audio.AudioConfig(stream=self._push)
        )
        if phrases:
            grammar = speechsdk.PhraseListGrammar.from_recognizer(self._recognizer)
            for phrase in phrases:
                grammar.addPhrase(phrase)

        def call(fn, *args):
            if fn:
                self._loop.call_soon_threadsafe(fn, *args)

        def recognized(evt):
            r = evt.result
            if r.reason == speechsdk.ResultReason.RecognizedSpeech and r.text:
                start = r.offset / TICKS_PER_S
                call(on_final, Final(r.text, start, start + r.duration / TICKS_PER_S))

        def canceled(evt):
            d = evt.cancellation_details
            if d.reason == speechsdk.CancellationReason.Error:
                call(on_error, f"Azure STT: {d.error_code} {d.error_details}"[:300])

        self._recognizer.recognized.connect(recognized)
        self._recognizer.canceled.connect(canceled)
        if on_partial:
            self._recognizer.recognizing.connect(lambda evt: call(on_partial, evt.result.text))
        self._started = False

    async def start(self) -> None:
        await asyncio.to_thread(lambda: self._recognizer.start_continuous_recognition_async().get())
        self._started = True

    def push(self, pcm16: bytes) -> None:
        self._push.write(pcm16)

    async def stop(self) -> None:
        """Ends the stream and the Azure session; safe to call more than once."""
        try:
            self._push.close()
        except Exception:
            pass
        if self._started:
            self._started = False
            await asyncio.to_thread(
                lambda: self._recognizer.stop_continuous_recognition_async().get()
            )
