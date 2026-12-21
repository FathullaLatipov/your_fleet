import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from voice_service.speech.elevenlabs_tts import (
    ElevenLabsError,
    ElevenLabsStreamTTS,
    StreamStats,
    request_body,
    stream_pcm,
)

PCM = b"\x01\x00" * 2400


def settings(**kw):
    base = dict(
        elevenlabs_api_key="k",
        elevenlabs_model="eleven_v4_turbo",
        elevenlabs_voice_id="v1",
        elevenlabs_voice_settings={},
        lab_session_s=120,
    )
    return SimpleNamespace(**{**base, **kw})


def recorder(calls, status=200, body=PCM, headers=None):
    def handler(req):
        calls.append(req)
        return httpx.Response(status, content=body, headers=headers or {})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_request_body_only_sends_what_is_set():
    assert request_body("Salom", "m", None) == {"text": "Salom", "model_id": "m"}
    body = request_body("Salom", "m", "uz", "Oldingi gap.", {"stability": 0.6}, 7)
    assert body["language_code"] == "uz" and body["previous_text"] == "Oldingi gap."
    assert body["voice_settings"] == {"stability": 0.6} and body["seed"] == 7


async def test_stream_asks_for_pcm_24k_and_records_first_audio_and_cost():
    calls = []
    stats = StreamStats()
    http = recorder(calls, headers={"character-cost": "12"})
    out = [c async for c in stream_pcm(http, "secret", "v1", {"text": "x"}, stats=stats)]
    assert b"".join(out) == PCM
    req = calls[0]
    assert req.url.path == "/v1/text-to-speech/v1/stream"
    assert req.url.params["output_format"] == "pcm_24000"
    assert req.headers["xi-api-key"] == "secret"
    assert stats.first_audio_s is not None and stats.character_cost == 12
    assert stats.audio_s == pytest.approx(0.1)


async def test_http_error_raises_with_status_and_no_retry():
    calls = []
    with pytest.raises(ElevenLabsError) as e:
        [c async for c in stream_pcm(recorder(calls, 401, b"bad key"), "k", "v", {})]
    assert e.value.status == 401 and len(calls) == 1


async def test_adapter_sends_previous_sentence_for_continuity():
    calls = []
    tts = ElevenLabsStreamTTS(settings(), http=recorder(calls))
    assert b"".join([c async for c in tts.stream("Birinchi gap.", "uz")]) == PCM
    [c async for c in tts.stream("Ikkinchi gap.", "uz")]
    first, second = (json.loads(r.content) for r in calls)
    assert "previous_text" not in first and first["language_code"] == "uz"
    assert second["previous_text"] == "Birinchi gap."
    assert first["model_id"] == "eleven_v4_turbo"


async def test_adapter_refuses_without_key_or_voice_and_never_calls():
    calls = []
    tts = ElevenLabsStreamTTS(settings(elevenlabs_voice_id=""), http=recorder(calls))
    with pytest.raises(ElevenLabsError):
        [c async for c in tts.stream("x", "uz")]
    assert calls == []


async def test_adapter_falls_back_to_first_lab_voice():
    calls = []
    tts = ElevenLabsStreamTTS(
        settings(elevenlabs_voice_id="", elevenlabs_voices={"Rina": "r1", "Nadia": "n1"}),
        http=recorder(calls),
    )
    [c async for c in tts.stream("Salom.", "uz")]
    assert calls[0].url.path == "/v1/text-to-speech/r1/stream"


async def test_adapter_runs_at_most_two_requests_at_once():
    import asyncio

    live = {"now": 0, "max": 0}

    async def handler(req):
        live["now"] += 1
        live["max"] = max(live["max"], live["now"])
        await asyncio.sleep(0.01)
        live["now"] -= 1
        return httpx.Response(200, content=PCM)

    class T(httpx.AsyncBaseTransport):
        async def handle_async_request(self, req):
            return await handler(req)

    tts = ElevenLabsStreamTTS(settings(), http=httpx.AsyncClient(transport=T()))

    async def one(text):
        return b"".join([c async for c in tts.stream(text, "uz")])

    await asyncio.gather(*(one(f"Gap {i}.") for i in range(5)))
    assert live["max"] == 2


NOT_FOUND = b'{"detail":{"code":"voice_not_found","status":"voice_not_found"}}'


def by_key(calls, missing_for):
    """Answers voice_not_found for the key in `missing_for`, audio for any other."""

    def handler(req):
        calls.append(req.headers["xi-api-key"])
        if req.headers["xi-api-key"] == missing_for:
            return httpx.Response(404, content=NOT_FOUND)
        return httpx.Response(200, content=PCM)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_voice_missing_in_first_account_uses_the_second_key_for_the_call():
    calls = []
    tts = ElevenLabsStreamTTS(
        settings(elevenlabs_api_key_2="k2"), http=by_key(calls, missing_for="k")
    )
    assert b"".join([c async for c in tts.stream("Hi.", "en")]) == PCM
    assert b"".join([c async for c in tts.stream("Again.", "en")]) == PCM
    assert calls == ["k", "k2", "k2"]  # the switch sticks for the rest of the call


async def test_voice_missing_without_a_second_key_still_fails():
    calls = []
    tts = ElevenLabsStreamTTS(settings(), http=by_key(calls, missing_for="k"))
    with pytest.raises(ElevenLabsError, match="voice_not_found"):
        [c async for c in tts.stream("Hi.", "en")]
    assert calls == ["k"]


async def test_other_errors_are_not_retried_with_the_second_key():
    calls = []
    tts = ElevenLabsStreamTTS(
        settings(elevenlabs_api_key_2="k2"),
        http=recorder(calls, status=401, body=b'{"detail":"invalid_api_key"}'),
    )
    with pytest.raises(ElevenLabsError):
        [c async for c in tts.stream("Hi.", "en")]
    assert len(calls) == 1


async def test_concurrent_requests_both_retry_with_the_second_key():
    """The opening line and the fillers are synthesized at once; the one that fails
    second must still retry after the other one has already switched keys."""
    calls, both_sent = [], asyncio.Event()

    async def handler(req):
        key = req.headers["xi-api-key"]
        calls.append(key)
        if key == "k":
            if calls.count("k") == 2:
                both_sent.set()
            await both_sent.wait()  # both are in flight before either is answered
            return httpx.Response(404, content=NOT_FOUND)
        return httpx.Response(200, content=PCM)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tts = ElevenLabsStreamTTS(settings(elevenlabs_api_key_2="k2"), http=http)

    async def say(text):
        return b"".join([c async for c in tts.stream(text, "uz")])

    assert await asyncio.gather(say("Assalomu alaykum."), say("Hmm.")) == [PCM, PCM]
    assert sorted(calls) == ["k", "k", "k2", "k2"]
