import asyncio
import base64
import json
from urllib.parse import parse_qs, urlsplit

import pytest

import voice_service.speech.elevenlabs_stream as els
from voice_service.lab_live import default_stt_factory
from voice_service.speech.azure_stream import AzureStreamingSTT
from voice_service.speech.elevenlabs_stream import (
    CHUNK_BYTES,
    ElevenLabsStreamError,
    ElevenLabsStreamingSTT,
)


class FakeWS:
    """Scripted server: feed() queues a server message, close() ends the stream."""

    def __init__(self):
        self.sent: list[dict] = []
        self._in: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def feed(self, message: dict) -> None:
        self._in.put_nowait(json.dumps(message))

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.closed = True
        self._in.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._in.get()
        if item is None:
            raise StopAsyncIteration
        return item


@pytest.fixture
def fake(monkeypatch):
    ws = FakeWS()
    seen = {}

    async def connect(url, additional_headers=None, **kwargs):
        seen["url"], seen["headers"] = url, additional_headers
        return ws

    monkeypatch.setattr(els, "connect", connect)
    monkeypatch.setattr(els, "TWIN_WAIT_S", 0.02)
    ws.seen = seen
    return ws


def make(settings, **kw):
    settings.elevenlabs_api_key = "sk_test"
    finals, partials, errors = [], [], []
    stt = ElevenLabsStreamingSTT(
        settings,
        "en",
        on_final=finals.append,
        on_partial=partials.append,
        on_error=errors.append,
        silence_ms=kw.get("silence_ms", 600),
    )
    return stt, finals, partials, errors


async def settle():
    for _ in range(5):
        await asyncio.sleep(0.03)


async def test_connects_with_vad_commits_timestamps_and_the_api_key(settings, fake):
    stt, *_ = make(settings, silence_ms=700)
    await stt.start()
    url = urlsplit(fake.seen["url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
    )
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q == {
        "model_id": "scribe_v2_realtime",
        "audio_format": "pcm_16000",
        "commit_strategy": "vad",
        "vad_silence_threshold_secs": "0.7",
        "language_code": "en",
        "include_timestamps": "true",
    }
    assert fake.seen["headers"] == {"xi-api-key": "sk_test"}
    await stt.stop()


async def test_silence_threshold_is_kept_inside_the_documented_range(settings, fake):
    for silence_ms, expected in ((100, "0.3"), (5000, "3")):
        stt, *_ = make(settings, silence_ms=silence_ms)
        await stt.start()
        q = parse_qs(urlsplit(fake.seen["url"]).query)
        assert q["vad_silence_threshold_secs"] == [expected]
        await stt.stop()


async def test_audio_goes_out_in_100ms_chunks_and_the_rest_on_stop(settings, fake):
    stt, *_ = make(settings)
    await stt.start()
    audio = bytes(range(256)) * 25  # 6400 bytes = 200 ms
    stt.push(audio[:4000])
    stt.push(audio[4000:] + b"\x07\x08")
    await settle()
    assert len(fake.sent) == 2
    for i, msg in enumerate(fake.sent):
        assert msg["message_type"] == "input_audio_chunk"
        assert msg["commit"] is False and msg["sample_rate"] == 16000
        chunk = audio[i * CHUNK_BYTES : (i + 1) * CHUNK_BYTES]
        assert base64.b64decode(msg["audio_base_64"]) == chunk
    await stt.stop()
    assert base64.b64decode(fake.sent[-1]["audio_base_64"]) == b"\x07\x08"
    assert fake.closed


async def test_timestamped_commit_is_the_one_final_with_word_times(settings, fake):
    stt, finals, partials, errors = make(settings)
    await stt.start()
    fake.feed({"message_type": "session_started", "session_id": "s1", "config": {}})
    fake.feed({"message_type": "partial_transcript", "text": "Hi, this is"})
    fake.feed({"message_type": "committed_transcript", "text": "Hi, this is Joe."})
    fake.feed(
        {
            "message_type": "committed_transcript_with_timestamps",
            "text": "Hi, this is Joe.",
            "words": [
                {"text": "Hi,", "start": 0.58, "end": 0.84, "type": "word"},
                {"text": " ", "start": 0.84, "end": 0.9, "type": "spacing"},
                {"text": "Joe.", "start": 1.5, "end": 1.92, "type": "word"},
            ],
        }
    )
    await settle()
    assert partials == ["Hi, this is"]
    assert [(f.text, f.speech_start_s, f.speech_end_s) for f in finals] == [
        ("Hi, this is Joe.", 0.58, 1.92)
    ]
    assert errors == []
    await stt.stop()


async def test_plain_commit_stands_in_when_its_twin_never_comes(settings, fake):
    stt, finals, _, _ = make(settings)
    await stt.start()
    stt.push(b"\0" * 32000)  # 1 s of audio so far
    fake.feed({"message_type": "committed_transcript", "text": "Four hundred dollars."})
    await settle()
    assert [f.text for f in finals] == ["Four hundred dollars."]
    assert finals[0].speech_end_s == pytest.approx(0.4)  # 1 s pushed - 0.6 s silence
    await stt.stop()


async def test_empty_commits_are_not_turns(settings, fake):
    stt, finals, _, _ = make(settings)
    await stt.start()
    fake.feed({"message_type": "committed_transcript", "text": "  "})
    fake.feed({"message_type": "committed_transcript_with_timestamps", "text": "", "words": []})
    await settle()
    assert finals == []
    await stt.stop()


async def test_server_errors_are_reported_without_ending_the_call(settings, fake):
    stt, finals, _, errors = make(settings)
    await stt.start()
    fake.feed({"message_type": "quota_exceeded", "error": "Out of credits"})
    fake.feed({"message_type": "committed_transcript_with_timestamps", "text": "Yes.", "words": []})
    await settle()
    assert errors == ["ElevenLabs STT: quota_exceeded Out of credits"]
    assert [f.text for f in finals] == ["Yes."]
    await stt.stop()


async def test_a_dropped_connection_is_reported(settings, fake):
    stt, _, _, errors = make(settings)
    await stt.start()
    await fake.close()  # the server goes away mid-call
    await settle()
    assert errors == ["ElevenLabs STT: connection closed"]
    await stt.stop()  # still safe
    await stt.stop()


async def test_failed_connect_raises_a_readable_error(settings, monkeypatch):
    async def connect(*a, **k):
        raise OSError("refused")

    monkeypatch.setattr(els, "connect", connect)
    stt, *_ = make(settings)
    with pytest.raises(ElevenLabsStreamError, match="ElevenLabs STT: could not connect"):
        await stt.start()


def test_needs_an_api_key(settings):
    settings.elevenlabs_api_key = None
    with pytest.raises(ElevenLabsStreamError, match="ELEVENLABS_API_KEY"):
        ElevenLabsStreamingSTT(settings, "en", on_final=lambda f: None)


async def test_english_calls_use_elevenlabs_by_default(settings, fake):
    settings.elevenlabs_api_key = "sk_test"
    stt = default_stt_factory(settings, "en", lambda f: None, None, None, None, 600)
    assert isinstance(stt, ElevenLabsStreamingSTT)


async def test_azure_can_still_be_chosen(settings, monkeypatch):
    settings.stt_by_language = {"en": "azure"}
    settings.azure_speech_key, settings.azure_speech_region = "k", "eastus"
    made = {}

    class FakeAzure:
        def __init__(self, *a, **k):
            made["azure"] = True

    import voice_service.lab_live as lab_live

    monkeypatch.setattr(lab_live, "AzureStreamingSTT", FakeAzure)
    default_stt_factory(settings, "en", lambda f: None, None, None, None, 600)
    assert made == {"azure": True}
    assert AzureStreamingSTT is not FakeAzure
