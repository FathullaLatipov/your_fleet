from voice_service.config import Settings
from voice_service.speech.base import SpeechToText, TextToSpeech
from voice_service.speech.mock import MockSpeech

STT_PROVIDERS = ("voicelab", "gemini-transcribe", "gemini", "azure", "whisper-local")


class SpeechConfigError(RuntimeError):
    pass


def _whisper_ready(settings: Settings) -> bool:
    from voice_service.speech.whisper_local import whisper_python

    return whisper_python(settings).exists()


def stt_configured(settings: Settings, provider: str) -> bool:
    return {
        "voicelab": settings.voicelab_enabled,
        "gemini": bool(settings.gemini_api_key),
        "gemini-transcribe": bool(settings.gemini_api_key),
        "azure": settings.azure_speech_enabled,
        "whisper-local": _whisper_ready(settings),
    }.get(provider, False)


def build_stt(settings: Settings, provider: str, vocabulary: bool = False) -> SpeechToText:
    """The STT for `provider`, with domain-term biasing when `vocabulary` is set.

    Raises SpeechConfigError when the provider is unknown or its key is missing;
    the providers without biasing (VoiceLab, prompted Gemini) ignore `vocabulary`.
    """
    if provider not in STT_PROVIDERS:
        raise SpeechConfigError(f"unknown STT provider {provider!r}; use one of {STT_PROVIDERS}")
    if not stt_configured(settings, provider):
        raise SpeechConfigError(f"STT provider {provider!r} has no key/endpoint configured")
    from voice_service.speech.vocabulary import vocabulary as terms

    if provider == "voicelab":
        from voice_service.speech.voicelab import VoiceLabSpeech

        return VoiceLabSpeech(settings)
    if provider == "gemini":
        from voice_service.speech.gemini import GeminiSTT

        return GeminiSTT(settings)
    if provider == "gemini-transcribe":
        from voice_service.speech.gemini import GeminiTranscribeSTT

        return GeminiTranscribeSTT(settings, vocabulary=terms(settings) if vocabulary else None)
    if provider == "whisper-local":
        from voice_service.speech.whisper_local import WhisperLocalSTT

        return WhisperLocalSTT(settings, vocabulary=terms(settings) if vocabulary else None)
    from voice_service.speech.azure import AzureFastSTT

    return AzureFastSTT(settings, phrases=terms(settings) if vocabulary else None)


def build_speech(settings: Settings) -> tuple[SpeechToText, TextToSpeech]:
    """VoiceLab when VOICELAB_API_KEY is set, otherwise a mock that needs no network.

    STT_PROVIDER picks who transcribes the caller; VoiceLab (or the mock) always
    speaks. A provider without its key falls back to that same VoiceLab/mock STT,
    so a half-configured .env never breaks a call.
    """
    stt: SpeechToText
    tts: TextToSpeech
    if settings.voicelab_enabled:
        from voice_service.speech.voicelab import VoiceLabSpeech

        stt = tts = VoiceLabSpeech(settings)
    else:
        stt = tts = MockSpeech()
    if settings.stt_provider != "voicelab" and stt_configured(settings, settings.stt_provider):
        stt = build_stt(settings, settings.stt_provider)
    return stt, tts


__all__ = [
    "STT_PROVIDERS",
    "SpeechConfigError",
    "SpeechToText",
    "TextToSpeech",
    "build_speech",
    "build_stt",
    "stt_configured",
]
