from pathlib import Path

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
    path = rec.finalize(True)
    assert path == str(tmp_path / "c1.wav")
    samples, rate = wav_to_pcm16((tmp_path / "c1.wav").read_bytes())
    assert rate == TWILIO_RATE
    assert samples.ndim == 1 and len(samples) == 1600 and np.abs(samples).max() > 0


def test_declined_deletes_file_and_returns_none(tmp_path):
    rec = Recorder("c2", True, str(tmp_path))
    rec.feed_inbound(_tone(800))
    (tmp_path / "c2.wav").write_bytes(b"partial")  # a partial already on disk
    assert rec.finalize(False) is None
    assert not (tmp_path / "c2.wav").exists()


def test_record_false_writes_nothing(tmp_path):
    rec = Recorder("c3", False, str(tmp_path))
    rec.feed_inbound(_tone(800))
    rec.feed_outbound(_tone(800))
    assert rec.finalize(True) is None
    assert list(tmp_path.iterdir()) == []


def test_unequal_lengths_mix_without_crash(tmp_path):
    rec = Recorder("c4", True, str(tmp_path), now=lambda: 5.0)
    rec.feed_inbound(_tone(1000))
    rec.feed_outbound(_tone(2500))
    path = rec.finalize(True)
    samples, _ = wav_to_pcm16(Path(path).read_bytes())
    assert len(samples) == 2500


def test_no_audio_returns_none(tmp_path):
    assert Recorder("c5", True, str(tmp_path)).finalize(True) is None


def _run_recorded_call(
    tmp_path, monkeypatch, record: bool, outcome_brain, put=None, post=None, store_out=None
):
    import json

    from fastapi.testclient import TestClient

    from tests.harness import media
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
    posts = []

    async def fake_post(url, token, body):
        if post:
            raise post
        posts.append(body)

    async def fake_put(url, token, path):
        puts.append(path)
        if put:
            raise put

    monkeypatch.setattr(callback, "post_result", fake_post)
    monkeypatch.setattr(callback, "put_recording", fake_put)
    settings = make_settings().model_copy(update={"recordings_dir": str(tmp_path)})
    app = app_with(settings, brain=outcome_brain, stt=ShopStream)
    add_job(app.state.store)
    app.state.store.jobs["call-1"].record = record
    if store_out is not None:
        store_out.extend([app.state.store, posts])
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
    assert list(tmp_path.iterdir()) == []  # uploaded, then the local copy is removed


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


def test_put_failure_still_leaves_no_file(tmp_path, monkeypatch):
    from tests.test_stream import QuoteBrain

    _run_recorded_call(tmp_path, monkeypatch, True, QuoteBrain(), put=RuntimeError("x"))
    assert list(tmp_path.iterdir()) == []


def test_post_failure_removes_the_file(tmp_path, monkeypatch):
    from tests.test_stream import QuoteBrain

    _run_recorded_call(tmp_path, monkeypatch, True, QuoteBrain(), post=RuntimeError("x"))
    assert list(tmp_path.iterdir()) == []


def test_finalize_failure_still_posts_result_and_releases_worker(tmp_path, monkeypatch):
    from tests.test_stream import QuoteBrain

    def boom(self, keep):
        raise OSError("disk full")

    monkeypatch.setattr(Recorder, "finalize", boom)
    out = []
    puts = _run_recorded_call(tmp_path, monkeypatch, True, QuoteBrain(), store_out=out)
    store, posts = out
    assert len(posts) == 1 and puts == []
    assert store.done["call-1"].is_set()


def test_finish_runs_even_if_finalize_raises(tmp_path, monkeypatch):
    from tests.test_stream import QuoteBrain
    from voice_service import app as app_mod

    async def boom(*a, **kw):
        raise RuntimeError("x")

    monkeypatch.setattr(app_mod, "_finalize", boom)
    out = []
    try:
        _run_recorded_call(tmp_path, monkeypatch, True, QuoteBrain(), store_out=out)
    except Exception:
        pass
    assert out[0].done["call-1"].is_set()  # store.finish ran


def test_speech_unanswered_at_hang_up_deletes_the_recording(tmp_path, monkeypatch):
    # Fail closed: the shop may have been refusing to be recorded when the call ended.
    from tests.test_stream import QuoteBrain
    from voice_service.phone_live import PhoneCall

    close = PhoneCall.close

    async def close_with_words_pending(self):
        report = await close(self)
        self.unheard = True
        return report

    monkeypatch.setattr(PhoneCall, "close", close_with_words_pending)
    puts = _run_recorded_call(tmp_path, monkeypatch, True, QuoteBrain())
    assert puts == []
    assert list(tmp_path.iterdir()) == []


def _act(outcome):
    return {"name": "set_outcome", "input": {"outcome": outcome}}


def test_keep_rule():
    from voice_service.app import _should_keep_recording as keep

    assert keep("quoted", [_act("quoted")])
    assert keep("no_quote", []) and keep("callback_requested", [])
    assert not keep("declined", [_act("declined")])
    assert not keep("quoted", [_act("declined"), _act("quoted")])  # the latch
    assert not keep("wrong_number", [_act("wrong_number")])
    for o in ("no_answer", "busy", "failed", "", "weird"):
        assert not keep(o, [])
    assert not keep("quoted", [_act("quoted")], unheard=True)


def test_mix_places_chunks_at_their_time_offsets(tmp_path):
    t = [100.0]
    rec = Recorder("c6", True, str(tmp_path), now=lambda: t[0])
    rec.feed_inbound(_tone(800))
    t[0] = 100.5  # half a second later
    rec.feed_outbound(_tone(800))
    samples, _ = wav_to_pcm16(Path(rec.finalize(True)).read_bytes())
    assert len(samples) == 4000 + 800
    assert np.abs(samples[:800]).max() > 0  # inbound at the start
    assert np.abs(samples[800:4000]).max() == 0  # silence between
    assert np.abs(samples[4000:]).max() > 0  # outbound later, not at sample 0


def test_call_id_cannot_traverse(tmp_path):
    rec = Recorder("../../evil", True, str(tmp_path))
    rec.feed_inbound(_tone(100))
    assert Path(rec.finalize(True)).parent == tmp_path
