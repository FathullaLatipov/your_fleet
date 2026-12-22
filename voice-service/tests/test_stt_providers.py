import json

import httpx
import numpy as np
import pytest

from voice_service.audio import pcm16_to_wav
from voice_service.speech import SpeechConfigError, build_speech, build_stt
from voice_service.speech.azure import AzureFastSTT, AzureSpeechError, endpoint
from voice_service.speech.gemini import GeminiError, GeminiSTT, GeminiTranscribeSTT
from voice_service.speech.vocabulary import DEFAULT_TERMS, vocabulary
from voice_service.speech.voicelab import VoiceLabSpeech

WAV = pcm16_to_wav(np.zeros(1600, dtype=np.int16), 16000)


def client(handler, base="http://stt"):
    return httpx.AsyncClient(base_url=base, transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------- Gemini transcribe


async def test_gemini_transcribe_sends_transcription_config(settings):
    settings.gemini_api_key = "g_test"
    seen = {}

    def handler(req):
        seen["path"], seen["json"] = req.url.path, json.loads(req.content)
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": "QuickBooks bor"}]}}]}
        )

    stt = GeminiTranscribeSTT(settings, vocabulary=["QuickBooks"], http=client(handler))
    assert await stt.transcribe(WAV, "uz") == "QuickBooks bor"
    assert seen["path"] == "/v1beta/models/gemini-3.5-transcribe:generateContent"
    config = seen["json"]["generationConfig"]["audioTranscriptionConfig"]
    assert config == {
        "mode": "VERBATIM",
        "languageCodes": ["uz-UZ"],
        "customVocabulary": ["QuickBooks"],
    }
    # no diarization/timestamps: they can't be combined with a custom vocabulary
    assert "inline_data" in seen["json"]["contents"][0]["parts"][0]


def test_gemini_transcribe_without_vocabulary_omits_it(settings):
    body = GeminiTranscribeSTT(settings, http=client(lambda r: None)).request(WAV, "en")
    assert body["generationConfig"]["audioTranscriptionConfig"] == {
        "mode": "VERBATIM",
        "languageCodes": ["en-US"],
    }


async def test_gemini_timeout_becomes_readable_error(settings):
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(GeminiError, match="no answer in time"):
        await GeminiTranscribeSTT(settings, http=client(handler)).transcribe(WAV, "uz")


# ---------------------------------------------------------------- Azure


def azure_settings(settings):
    settings.azure_speech_key = "az_test"
    settings.azure_speech_endpoint = "https://res.cognitiveservices.azure.com/"
    return settings


async def test_azure_posts_multipart_with_locale_and_phrase_list(settings):
    azure_settings(settings)
    seen = {}

    def handler(req):
        seen["url"], seen["key"] = req.url, req.headers["Ocp-Apim-Subscription-Key"]
        seen["body"] = req.content
        return httpx.Response(
            200, json={"combinedPhrases": [{"text": "Factoring RTS orqali."}], "phrases": []}
        )

    stt = AzureFastSTT(settings, phrases=["factoring", "RTS"], http=client(handler))
    assert await stt.transcribe(WAV, "uz") == "Factoring RTS orqali."
    assert seen["url"].path == "/speechtotext/transcriptions:transcribe"
    assert seen["url"].params["api-version"] == "2025-10-15"
    assert seen["key"] == "az_test"
    assert b'name="audio"' in seen["body"] and b'"uz-UZ"' in seen["body"]
    assert b'"phraseList": {"phrases": ["factoring", "RTS"]}' in seen["body"]


def test_azure_definition_plain_has_no_phrase_list(settings):
    stt = AzureFastSTT(azure_settings(settings), http=client(lambda r: None))
    assert stt.definition("en") == {"locales": ["en-US"]}


async def test_azure_retries_429_then_succeeds(settings):
    azure_settings(settings)
    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"combinedPhrases": [{"text": "ok"}]})

    stt = AzureFastSTT(settings, http=client(handler), backoff_s=0)
    assert await stt.transcribe(WAV, "uz") == "ok" and len(calls) == 2


async def test_azure_errors_are_readable(settings):
    azure_settings(settings)
    stt = AzureFastSTT(settings, http=client(lambda r: httpx.Response(401, text="bad key")))
    with pytest.raises(AzureSpeechError, match="401"):
        await stt.transcribe(WAV, "uz")

    def slow(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(AzureSpeechError, match="no answer in time"):
        await AzureFastSTT(settings, http=client(slow)).transcribe(WAV, "uz")

    always_429 = AzureFastSTT(settings, http=client(lambda r: httpx.Response(429)), backoff_s=0)
    with pytest.raises(AzureSpeechError, match="429"):
        await always_429.transcribe(WAV, "uz")


def test_azure_endpoint_from_region_or_endpoint(settings):
    settings.azure_speech_region = "westeurope"
    assert endpoint(settings) == "https://westeurope.api.cognitive.microsoft.com"
    settings.azure_speech_endpoint = "https://res.cognitiveservices.azure.com/"
    assert endpoint(settings) == "https://res.cognitiveservices.azure.com"
    settings.azure_speech_endpoint = settings.azure_speech_region = None
    with pytest.raises(AzureSpeechError):
        endpoint(settings)


# ---------------------------------------------------------------- selection


def test_build_stt_picks_provider_and_vocabulary(settings):
    settings.voicelab_api_key, settings.gemini_api_key = "vlk_test", "g_test"
    azure_settings(settings)
    assert isinstance(build_stt(settings, "voicelab"), VoiceLabSpeech)
    assert isinstance(build_stt(settings, "gemini"), GeminiSTT)
    plain = build_stt(settings, "gemini-transcribe")
    biased = build_stt(settings, "gemini-transcribe", vocabulary=True)
    assert plain.vocabulary == [] and biased.vocabulary == DEFAULT_TERMS
    assert build_stt(settings, "azure", vocabulary=True).phrases == DEFAULT_TERMS


def test_build_stt_refuses_unknown_or_unkeyed(settings):
    with pytest.raises(SpeechConfigError, match="unknown"):
        build_stt(settings, "whisper")
    with pytest.raises(SpeechConfigError, match="no key"):
        build_stt(settings, "azure")


def test_build_speech_follows_stt_provider_and_falls_back(settings):
    settings.voicelab_api_key = "vlk_test"
    settings.stt_provider = "azure"  # chosen but not configured: stays on VoiceLab
    stt, tts = build_speech(settings)
    assert isinstance(stt, VoiceLabSpeech)
    azure_settings(settings)
    stt, tts = build_speech(settings)
    assert isinstance(stt, AzureFastSTT) and isinstance(tts, VoiceLabSpeech)
    settings.stt_provider, settings.gemini_api_key = "gemini-transcribe", "g_test"
    assert isinstance(build_speech(settings)[0], GeminiTranscribeSTT)


def test_vocabulary_from_settings_deduplicates(settings):
    settings.stt_vocabulary = ["RTS", " rts ", "QuickBooks", ""]
    assert vocabulary(settings) == ["RTS", "QuickBooks"]
    settings.stt_vocabulary = []
    assert vocabulary(settings) == DEFAULT_TERMS
