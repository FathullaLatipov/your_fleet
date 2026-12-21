"""Audio helpers: G.711 mu-law (Twilio's format), resampling, WAV, turn detection."""

import io
import wave
from collections.abc import Iterator
from dataclasses import dataclass, field

import numpy as np

TWILIO_RATE = 8000
FRAME_MS = 20
FRAME_BYTES = TWILIO_RATE * FRAME_MS // 1000  # 160 mu-law bytes per 20 ms frame

_BIAS = 0x84
_CLIP = 32635


def _build_decode_table() -> np.ndarray:
    table = np.zeros(256, dtype=np.int16)
    for i in range(256):
        u = ~i & 0xFF
        sign = u & 0x80
        exponent = (u >> 4) & 0x07
        mantissa = u & 0x0F
        sample = (((mantissa << 3) + _BIAS) << exponent) - _BIAS
        table[i] = -sample if sign else sample
    return table


_DECODE = _build_decode_table()


def ulaw_to_pcm16(data: bytes) -> np.ndarray:
    return _DECODE[np.frombuffer(data, dtype=np.uint8)]


def pcm16_to_ulaw(samples: np.ndarray) -> bytes:
    s = samples.astype(np.int32)
    sign = np.where(s < 0, 0x80, 0)
    mag = np.minimum(np.abs(s), _CLIP) + _BIAS
    exponent = np.floor(np.log2(mag)).astype(np.int32) - 7
    exponent = np.clip(exponent, 0, 7)
    mantissa = (mag >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa) & 0xFF).astype(np.uint8).tobytes()


def louder_ulaw(data: bytes, gain: float) -> bytes:
    """Mu-law audio `gain` times louder. Peaks are limited softly (tanh) instead of
    clipped, so a loud syllable doesn't crackle."""
    if gain == 1.0 or not data:
        return data
    x = ulaw_to_pcm16(data).astype(np.float32) * (gain / 32768)
    return pcm16_to_ulaw(np.tanh(x) * 32767)


def _lowpass(samples: np.ndarray, cutoff: float, rate: int, taps: int = 101) -> np.ndarray:
    """Windowed-sinc low-pass filter, `cutoff` in Hz."""
    n = np.arange(taps) - (taps - 1) / 2
    kernel = np.sinc(2 * cutoff / rate * n) * np.hamming(taps)
    kernel /= kernel.sum()
    return np.convolve(samples.astype(np.float64), kernel, mode="same")


def resample(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Linear-interpolation resampling, low-passed first when downsampling.

    Without the filter, everything above the new Nyquist frequency (the "s" and
    "sh" sounds of 24 kHz TTS going to 8 kHz) folds back as audible hiss.
    """
    if src_rate == dst_rate or len(samples) == 0:
        return samples.astype(np.int16)
    if dst_rate < src_rate:
        samples = _lowpass(samples, 0.45 * dst_rate, src_rate)
    duration = len(samples) / src_rate
    n_out = max(1, int(round(duration * dst_rate)))
    x_src = np.arange(len(samples)) / src_rate
    x_dst = np.arange(n_out) / dst_rate
    out = np.interp(x_dst, x_src, samples.astype(np.float64))
    return np.clip(np.round(out), -32768, 32767).astype(np.int16)


def pcm16_to_wav(samples: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype("<i2").tobytes())
    return buf.getvalue()


def wav_to_pcm16(data: bytes) -> tuple[np.ndarray, int]:
    """Decode a PCM WAV to mono int16 samples and its sample rate."""
    with wave.open(io.BytesIO(data), "rb") as w:
        channels, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(w.getnframes())
    if width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.int32)
    elif width == 4:
        samples = (np.frombuffer(raw, dtype="<i4") >> 16).astype(np.int32)
    elif width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.int32) - 128) << 8
    else:
        raise ValueError(f"unsupported WAV sample width: {width}")
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int32)
    return samples.astype(np.int16), rate


def wav_to_ulaw_frames(data: bytes) -> Iterator[bytes]:
    """Convert a TTS WAV into 20 ms mu-law frames ready to send to Twilio."""
    samples, rate = wav_to_pcm16(data)
    ulaw = pcm16_to_ulaw(resample(samples, rate, TWILIO_RATE))
    for i in range(0, len(ulaw), FRAME_BYTES):
        yield ulaw[i : i + FRAME_BYTES]


def normalize(samples: np.ndarray, peak: float = 0.9, max_gain: float = 10.0) -> np.ndarray:
    """Raise quiet speech to `peak` of full scale (never louder than `max_gain`x).

    A quiet microphone or phone line costs recognition accuracy; loud audio is
    left as it is.
    """
    top = float(np.max(np.abs(samples.astype(np.int32)))) if len(samples) else 0.0
    if top == 0:
        return samples.astype(np.int16)
    gain = min(max_gain, peak * 32767 / top)
    if gain <= 1:
        return samples.astype(np.int16)
    return np.clip(samples.astype(np.float64) * gain, -32768, 32767).astype(np.int16)


def trim_silence(
    samples: np.ndarray,
    rate: int,
    threshold: float = 150.0,
    lead_ms: int = 120,
    tail_ms: int = 60,
) -> np.ndarray:
    """Cut leading and trailing silence down to `lead_ms` / `tail_ms`.

    TTS pads every clip with 100-600 ms of silence at each end; spoken one after
    another, those pads add up to an audible break between sentences. The lead
    is kept longer and the threshold low so a soft first sound (the "R" of
    "Rahmat") is not cut off.
    """
    frame = max(1, rate // 100)  # 10 ms
    loud = [i for i in range(0, len(samples), frame) if rms(samples[i : i + frame]) >= threshold]
    if not loud:
        return samples
    lead, tail = rate * lead_ms // 1000, rate * tail_ms // 1000
    return samples[max(0, loud[0] - lead) : min(len(samples), loud[-1] + frame + tail)]


def rms(samples: np.ndarray) -> float:
    if len(samples) == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))


@dataclass
class TurnDetector:
    """Energy-based end-of-utterance detection on 20 ms mu-law frames.

    `push` returns the caller's finished utterance as PCM16 at 8 kHz once
    `silence_ms` of quiet follows at least `min_speech_ms` of speech.
    """

    energy_threshold: int = 500
    silence_ms: int = 700
    min_speech_ms: int = 200
    _speech: list[np.ndarray] = field(default_factory=list)
    _speech_ms: int = 0
    _silence_ms: int = 0

    @property
    def in_speech(self) -> bool:
        return self._speech_ms >= self.min_speech_ms

    def push(self, frame: bytes) -> np.ndarray | None:
        pcm = ulaw_to_pcm16(frame)
        loud = rms(pcm) >= self.energy_threshold
        if loud:
            self._speech.append(pcm)
            self._speech_ms += FRAME_MS
            self._silence_ms = 0
            return None
        if not self._speech:
            return None
        self._speech.append(pcm)  # keep trailing quiet so words are not clipped
        self._silence_ms += FRAME_MS
        if self._silence_ms < self.silence_ms:
            return None
        utterance = np.concatenate(self._speech) if self.in_speech else None
        self.reset()
        return utterance

    def reset(self) -> None:
        self._speech = []
        self._speech_ms = 0
        self._silence_ms = 0
