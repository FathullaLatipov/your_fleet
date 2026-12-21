import numpy as np

from voice_service.audio import TWILIO_RATE, pcm16_to_ulaw, wav_to_pcm16
from voice_service.recording import Recorder


def _tone(n: int, amp: int = 8000) -> bytes:
    t = np.arange(n)
    return pcm16_to_ulaw((np.sin(t / 5.0) * amp).astype(np.int16))


def test_quoted_writes_nonempty_8k_mono_wav(tmp_path):
    rec = Recorder("c1", True, str(tmp_path))
    rec.feed_inbound(_tone(1600))
    rec.feed_outbound(_tone(1600))
    path = rec.finalize("quoted")
    assert path == str(tmp_path / "c1.wav")
    samples, rate = wav_to_pcm16((tmp_path / "c1.wav").read_bytes())
    assert rate == TWILIO_RATE
    assert samples.ndim == 1 and len(samples) == 1600 and np.abs(samples).max() > 0


def test_declined_deletes_file_and_returns_none(tmp_path):
    rec = Recorder("c2", True, str(tmp_path))
    rec.feed_inbound(_tone(800))
    (tmp_path / "c2.wav").write_bytes(b"partial")  # a partial already on disk
    assert rec.finalize("declined") is None
    assert not (tmp_path / "c2.wav").exists()


def test_record_false_writes_nothing(tmp_path):
    rec = Recorder("c3", False, str(tmp_path))
    rec.feed_inbound(_tone(800))
    rec.feed_outbound(_tone(800))
    assert rec.finalize("quoted") is None
    assert list(tmp_path.iterdir()) == []


def test_unequal_lengths_mix_without_crash(tmp_path):
    rec = Recorder("c4", True, str(tmp_path))
    rec.feed_inbound(_tone(1000))
    rec.feed_outbound(_tone(2500))
    path = rec.finalize("quoted")
    samples, _ = wav_to_pcm16(open(path, "rb").read())
    assert len(samples) == 2500


def test_no_audio_returns_none(tmp_path):
    assert Recorder("c5", True, str(tmp_path)).finalize("quoted") is None


def _run_recorded_call(tmp_path, monkeypatch, record: bool, outcome_brain):
    import json

    from fastapi.testclient import TestClient

    from tests.test_phone import media
    from tests.test_stream import (
        ShopStream,
        add_job,
        app_with,
        connect,
        make_settings,
        start_event,
        until,
    )
    from voice_service import callback
    from voice_service.phone_live import silence_ulaw

    puts = []

    async def fake_post(url, token, body):
        pass

    async def fake_put(url, token, path):
        puts.append(path)

    monkeypatch.setattr(callback, "post_result", fake_post)
    monkeypatch.setattr(callback, "put_recording", fake_put)
    settings = make_settings().model_copy(update={"recordings_dir": str(tmp_path)})
    app = app_with(settings, brain=outcome_brain, stt=ShopStream)
    add_job(app.state.store)
    app.state.store.jobs["call-1"].record = record
    client = TestClient(app)
    with connect(client) as ws:
        ws.send_text(json.dumps(start_event()))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "mark", "mark": {"name": "turn-0"}}))
        ws.send_text(json.dumps(media(silence_ulaw(1.0))))
        until(ws, "mark")
        ws.send_text(json.dumps({"event": "stop"}))
    return puts


def test_stream_records_and_uploads_a_quoted_call(tmp_path, monkeypatch):
    from tests.test_stream import QuoteBrain

    puts = _run_recorded_call(tmp_path, monkeypatch, True, QuoteBrain())
    assert puts == [str(tmp_path / "call-1.wav")]
    assert (tmp_path / "call-1.wav").stat().st_size > 44


def test_stream_declined_call_deletes_and_skips_upload(tmp_path, monkeypatch):
    from tests.test_stream import QuoteBrain

    class DeclinedBrain(QuoteBrain):
        async def reply(self, *a, **kw):
            r = await super().reply(*a, **kw)
            r.actions[-1].input["outcome"] = "declined"
            return r

    puts = _run_recorded_call(tmp_path, monkeypatch, True, DeclinedBrain())
    assert puts == []
    assert not (tmp_path / "call-1.wav").exists()


def test_stream_record_false_writes_and_uploads_nothing(tmp_path, monkeypatch):
    from tests.test_stream import QuoteBrain

    puts = _run_recorded_call(tmp_path, monkeypatch, False, QuoteBrain())
    assert puts == [] and list(tmp_path.iterdir()) == []
