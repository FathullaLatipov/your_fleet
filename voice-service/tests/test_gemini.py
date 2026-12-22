import base64

import httpx
import numpy as np
import pytest

from voice_service.audio import pcm16_to_wav
from voice_service.speech import build_speech
from voice_service.speech.gemini import GeminiError, GeminiSTT
from voice_service.speech.voicelab import VoiceLabSpeech


def gemini_http(seen: dict, status: int = 200, body: dict | None = None):
    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["key"] = req.headers.get("x-goog-api-key")
        seen["json"] = __import__("json").loads(req.content)
        reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "thinking...", "thought": True},
                            {"text": ' "Ikkita mashinam bor." \n'},
                        ]
                    }
                }
            ]
        }
        return httpx.Response(status, json=body if body is not None else reply)

    return httpx.AsyncClient(base_url="http://gemini", transport=httpx.MockTransport(handler))


async def test_transcribe_sends_inline_wav_and_returns_answer_text(settings):
    settings.gemini_api_key = "g_test"
    seen: dict = {}
    wav = pcm16_to_wav(np.zeros(1600, dtype=np.int16), 16000)
    stt = GeminiSTT(settings, model="gemini-x", http=gemini_http(seen))

    text = await stt.transcribe(wav, "uz")

    assert text == "Ikkita mashinam bor."
    assert seen["path"] == "/v1beta/models/gemini-x:generateContent"
    assert seen["key"] == "g_test"
    parts = seen["json"]["contents"][0]["parts"]
    assert base64.b64decode(parts[0]["inline_data"]["data"]) == wav
    assert "o'zbek" in parts[1]["text"]
    assert seen["json"]["generationConfig"] == {}


def test_thinking_is_turned_down_per_model_family():
    from voice_service.speech.gemini import generation_config

    assert generation_config("gemini-3.6-flash") == {"thinkingConfig": {"thinkingLevel": "minimal"}}
    assert generation_config("gemini-2.5-flash") == {"thinkingConfig": {"thinkingBudget": 0}}


async def test_transcribe_no_candidates_is_empty_and_http_error_raises(settings):
    settings.gemini_api_key = "g_test"
    wav = pcm16_to_wav(np.zeros(1600, dtype=np.int16), 16000)
    assert await GeminiSTT(settings, http=gemini_http({}, body={})).transcribe(wav, "uz") == ""
    with pytest.raises(GeminiError, match="403"):
        await GeminiSTT(settings, http=gemini_http({}, status=403, body={})).transcribe(wav, "uz")


def test_build_speech_uses_gemini_only_when_chosen_and_keyed(settings):
    settings.voicelab_api_key = "vlk_test"
    stt, tts = build_speech(settings)
    assert isinstance(stt, VoiceLabSpeech)

    settings.stt_provider, settings.gemini_api_key = "gemini", "g_test"
    stt, tts = build_speech(settings)
    assert isinstance(stt, GeminiSTT) and isinstance(tts, VoiceLabSpeech)
