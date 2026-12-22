import json

import httpx
import numpy as np
import pytest
from websockets.asyncio.server import serve

from voice_service.audio import pcm16_to_wav, wav_to_pcm16
from voice_service.speech.voicelab import VoiceLabError, VoiceLabSpeech


@pytest.fixture
async def fake_voicelab():
    """A local stand-in for VoiceLab's realtime STT and TTS WebSockets."""
    seen = {"headers": [], "stt_start": None, "stt_bytes": 0, "tts_request": None}

    async def handler(ws):
        seen["headers"].append(ws.request.headers.get("xvl-api-key"))
        path = ws.request.path
        await ws.send(json.dumps({"event": "ready"}))
        if path == "/v1/stt/stream":
            async for msg in ws:
                if isinstance(msg, bytes):
                    seen["stt_bytes"] += len(msg)
                elif json.loads(msg).get("type") == "start":
                    seen["stt_start"] = json.loads(msg)
                elif seen["stt_start"]["language"] in ("silence", "broken"):
                    # what VoiceLab answers for silence, or for a non-speech failure
                    silent = seen["stt_start"]["language"] == "silence"
                    code = "no_speech_detected" if silent else "invalid_audio"
                    await ws.send(json.dumps({"event": "error", "code": code}))
                    return
                else:
                    await ws.send(json.dumps({"event": "final", "text": " Salom dunyo "}))
                    return
        elif path == "/v1/tts/stream":
            seen["tts_request"] = json.loads(await ws.recv())
            if seen["tts_request"]["voice_id"] == "voice_bad":
                await ws.send(json.dumps({"event": "error", "code": "voice_unavailable"}))
                return
            await ws.send(np.zeros(2400, dtype="<i2").tobytes())  # 100 ms at 24 kHz
            await ws.send(np.zeros(2400, dtype="<i2").tobytes())
            await ws.send(json.dumps({"event": "done", "duration_ms": 200}))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}", seen


def voices_http(voices):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == "Bearer vlk_test"
        return httpx.Response(200, json={"data": voices})

    return httpx.AsyncClient(base_url="http://voices", transport=httpx.MockTransport(handler))


async def test_transcribe_streams_16k_pcm_and_returns_final_text(settings, fake_voicelab):
    url, seen = fake_voicelab
    settings.voicelab_api_key, settings.voicelab_api_url = "vlk_test", url
    wav = pcm16_to_wav(np.zeros(8000, dtype=np.int16), 8000)  # 1 s at 8 kHz

    text = await VoiceLabSpeech(settings).transcribe(wav, "uz")

    assert text == "Salom dunyo"
    assert seen["headers"] == ["vlk_test"]
    assert seen["stt_start"]["sample_rate"] == 16000 and seen["stt_start"]["language"] == "uz"
    assert seen["stt_bytes"] == 32000  # resampled to 16 kHz, 2 bytes per sample


async def test_synthesize_uses_first_listed_voice_and_returns_24k_wav(settings, fake_voicelab):
    url, seen = fake_voicelab
    settings.voicelab_api_key, settings.voicelab_api_url = "vlk_test", url
    speech = VoiceLabSpeech(settings, http=voices_http([{"id": "voice_lola"}, {"id": "voice_2"}]))

    wav = await speech.synthesize("Assalomu alaykum", "uz")

    samples, rate = wav_to_pcm16(wav)
    assert (rate, len(samples)) == (24000, 4800)
    assert seen["tts_request"] == {
        "text": "Assalomu alaykum",
        "language": "uz",
        "voice_id": "voice_lola",
        "speed": 1,
    }


async def test_synthesize_raises_on_error_event(settings, fake_voicelab):
    url, _ = fake_voicelab
    settings.voicelab_api_key, settings.voicelab_api_url = "vlk_test", url
    settings.voicelab_voice_id = "voice_bad"
    with pytest.raises(VoiceLabError, match="voice_unavailable"):
        await VoiceLabSpeech(settings).synthesize("Salom", "uz")


async def test_transcribe_treats_no_speech_as_empty_text(settings, fake_voicelab):
    url, _ = fake_voicelab
    settings.voicelab_api_key, settings.voicelab_api_url = "vlk_test", url
    speech = VoiceLabSpeech(settings)
    wav = pcm16_to_wav(np.zeros(1600, dtype=np.int16), 16000)

    assert await speech.transcribe(wav, "silence") == ""
    with pytest.raises(VoiceLabError, match="invalid_audio") as err:
        await speech.transcribe(wav, "broken")
    assert err.value.code == "invalid_audio"


async def test_voice_per_language_wins_over_single_voice(settings):
    settings.voicelab_voice_id = "voice_gulnoza"
    settings.voicelab_voice_ids = {"en": "voice_david"}
    speech = VoiceLabSpeech(settings)
    assert await speech.voice_id("en") == "voice_david"
    assert await speech.voice_id("uz") == "voice_gulnoza"


async def test_stream_yields_whole_samples_until_done(settings, monkeypatch):
    import json as _json

    import voice_service.speech.voicelab as vl

    settings.voicelab_api_key, settings.voicelab_voice_id = "k", "lola"

    class FakeWS:
        def __init__(self):
            self.sent = []
            self.msgs = [
                _json.dumps({"event": "ready"}),
                b"\x01\x02\x03",
                b"\x04",
                _json.dumps({"event": "done"}),
            ]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def send(self, m):
            self.sent.append(_json.loads(m))

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.msgs:
                raise StopAsyncIteration
            return self.msgs.pop(0)

    ws = FakeWS()
    monkeypatch.setattr(vl, "connect", lambda *a, **k: ws)
    speech = vl.VoiceLabSpeech(settings)
    chunks = [c async for c in speech.stream("Salom.", "uz")]
    assert chunks == [b"\x01\x02", b"\x03\x04"]
    assert ws.sent[0]["voice_id"] == "lola" and ws.sent[0]["text"] == "Salom."
