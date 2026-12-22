import numpy as np

from tests.conftest import silence_frames, tone_frames
from voice_service.audio import (
    TurnDetector,
    normalize,
    pcm16_to_ulaw,
    pcm16_to_wav,
    resample,
    rms,
    ulaw_to_pcm16,
    wav_to_pcm16,
    wav_to_ulaw_frames,
)


def test_ulaw_round_trip_is_close():
    samples = np.array([0, 100, -100, 1000, -1000, 12000, -12000, 32000, -32000], dtype=np.int16)
    decoded = ulaw_to_pcm16(pcm16_to_ulaw(samples)).astype(np.int32)
    # G.711 is lossy; error grows with magnitude but stays within ~3%.
    assert np.all(np.abs(decoded - samples) <= np.maximum(16, np.abs(samples) * 0.03))


def test_ulaw_silence_byte():
    assert pcm16_to_ulaw(np.zeros(1, dtype=np.int16)) == b"\xff"


def test_resample_changes_length_by_rate():
    samples = np.zeros(16000, dtype=np.int16)
    assert len(resample(samples, 16000, 8000)) == 8000
    assert len(resample(samples, 16000, 24000)) == 24000


def test_wav_round_trip():
    samples = (np.arange(400) * 50).astype(np.int16)
    decoded, rate = wav_to_pcm16(pcm16_to_wav(samples, 16000))
    assert rate == 16000
    assert np.array_equal(decoded, samples)


def test_wav_to_ulaw_frames_are_20ms_at_8khz():
    wav = pcm16_to_wav(np.zeros(16000, dtype=np.int16), 16000)  # 1 s
    frames = list(wav_to_ulaw_frames(wav))
    assert len(frames) == 50
    assert all(len(f) == 160 for f in frames)


def test_turn_detector_emits_after_silence():
    det = TurnDetector(energy_threshold=500, silence_ms=200, min_speech_ms=100)
    outputs = [det.push(f) for f in tone_frames(400) + silence_frames(300)]
    utterances = [u for u in outputs if u is not None]
    assert len(utterances) == 1
    assert len(utterances[0]) >= 400 * 8  # 8 samples per ms


def test_turn_detector_ignores_short_noise():
    det = TurnDetector(energy_threshold=500, silence_ms=200, min_speech_ms=200)
    outputs = [det.push(f) for f in tone_frames(40) + silence_frames(400)]
    assert all(u is None for u in outputs)


def test_normalize_raises_quiet_audio_and_leaves_loud_audio():
    quiet = np.array([0, 1000, -2000, 500], dtype=np.int16)
    out = normalize(quiet)
    assert np.max(np.abs(out)) > 18000  # 10x cap: -2000 -> -20000
    assert np.array_equal(np.sign(out), np.sign(quiet))
    loud = np.array([0, 30000, -31000], dtype=np.int16)
    assert np.array_equal(normalize(loud), loud)
    assert np.array_equal(normalize(np.zeros(3, dtype=np.int16)), np.zeros(3, dtype=np.int16))


def test_downsampling_filters_out_tones_above_the_new_nyquist():
    t = np.arange(24000) / 24000
    voice = 8000 * np.sin(2 * np.pi * 1000 * t)  # 1 kHz: must survive
    hiss = 8000 * np.sin(2 * np.pi * 6000 * t)  # 6 kHz: above 4 kHz, would alias to 2 kHz
    kept = resample(voice.astype(np.int16), 24000, 8000)
    folded = resample(hiss.astype(np.int16), 24000, 8000)
    assert rms(kept[100:-100]) > 0.9 * 8000 / np.sqrt(2)
    assert rms(folded[100:-100]) < 0.05 * 8000 / np.sqrt(2)


def test_trim_silence_keeps_120ms_before_and_60ms_after_the_sound():
    from voice_service.audio import trim_silence

    clip = np.zeros(24000, dtype=np.int16)  # 1 s at 24 kHz
    clip[6000:12000] = 5000  # sound from 250 ms to 500 ms
    out = trim_silence(clip, 24000)
    assert len(out) == 2880 + 6000 + 1440  # 120 ms lead + sound + 60 ms tail
    assert np.array_equal(trim_silence(np.zeros(100, dtype=np.int16), 24000), np.zeros(100))


