"""Per-call recording: mix the inbound and outbound mu-law into one mono 8 kHz WAV.

Audio is buffered in memory and only written at finalize, so a call whose consent is
withdrawn never leaves a file on disk. The buffer is bounded by the max call length
(~8 KB/s per track), which is fine at single-call scale. Logs carry the call_id only,
never audio, phone numbers or transcripts.
"""

import logging
import time
from collections.abc import Callable
from pathlib import Path

import numpy as np

from voice_service.audio import TWILIO_RATE, pcm16_to_wav, ulaw_to_pcm16

log = logging.getLogger(__name__)


class Recorder:
    def __init__(
        self,
        call_id: str,
        record: bool,
        recordings_dir: str,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.call_id = call_id
        self.record = record
        # Path(...).name strips any directory part: a call_id can never escape the dir.
        self.path = Path(recordings_dir) / f"{Path(call_id).name or 'call'}.wav"
        self._now = now
        self._t0: float | None = None
        self._tracks: dict[str, list[tuple[float, bytes]]] = {"in": [], "out": []}

    def feed_inbound(self, ulaw: bytes) -> None:
        self._feed("in", ulaw)

    def feed_outbound(self, ulaw: bytes) -> None:
        self._feed("out", ulaw)

    def _feed(self, track: str, ulaw: bytes) -> None:
        if not self.record or not ulaw:
            return
        t = self._now()
        if self._t0 is None:
            self._t0 = t
        self._tracks[track].append((t, ulaw))

    def finalize(self, keep: bool) -> str | None:
        """Write the WAV and return its path. With keep False (consent withdrawn or an
        outcome we do not retain), not recording, or no audio: no file, any partial is
        removed, and None is returned."""
        if not (self.record and keep):
            self.path.unlink(missing_ok=True)
            self._tracks = {"in": [], "out": []}
            return None
        if self._t0 is None:
            return None
        # Chunks sit at their arrival offset from the first feed. Outbound stays bursty
        # within a turn and barge-in `clear` audio is not dropped; playback-faithful
        # timing is an edge concern.
        a = self._lay("in")
        b = self._lay("out")
        n = max(len(a), len(b))
        mixed = np.pad(a, (0, n - len(a))) + np.pad(b, (0, n - len(b)))
        mixed = np.clip(mixed, -32768, 32767).astype(np.int16)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(pcm16_to_wav(mixed, TWILIO_RATE))
        self._tracks = {"in": [], "out": []}
        log.info("recording written call_id=%s", self.call_id)
        return str(self.path)

    def _lay(self, track: str) -> np.ndarray:
        placed = []
        end = 0
        for t, ulaw in self._tracks[track]:
            pcm = ulaw_to_pcm16(ulaw).astype(np.int32)
            off = round((t - self._t0) * TWILIO_RATE)
            placed.append((off, pcm))
            end = max(end, off + len(pcm))
        buf = np.zeros(end, dtype=np.int32)
        for off, pcm in placed:
            buf[off : off + len(pcm)] += pcm  # chunks that overlap in time add
        return buf
