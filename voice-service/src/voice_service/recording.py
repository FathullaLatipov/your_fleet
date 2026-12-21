"""Per-call recording: mix the inbound and outbound mu-law into one mono 8 kHz WAV.

Audio is buffered in memory and only written at finalize, so a shop that objects to
being recorded (outcome "declined") never leaves a file on disk. Logs carry the call_id
only, never audio, phone numbers or transcripts.
"""

import logging
from pathlib import Path

import numpy as np

from voice_service.audio import TWILIO_RATE, pcm16_to_wav, ulaw_to_pcm16

log = logging.getLogger(__name__)


class Recorder:
    def __init__(self, call_id: str, record: bool, recordings_dir: str) -> None:
        self.call_id = call_id
        self.record = record
        self.path = Path(recordings_dir) / f"{call_id}.wav"
        self._inbound = bytearray()
        self._outbound = bytearray()

    def feed_inbound(self, ulaw: bytes) -> None:
        if self.record:
            self._inbound += ulaw

    def feed_outbound(self, ulaw: bytes) -> None:
        if self.record:
            self._outbound += ulaw

    def finalize(self, outcome: str) -> str | None:
        """Write the WAV and return its path; None (and no file) if not recording, no audio,
        or the shop objected (outcome "declined")."""
        if outcome == "declined" or not self.record:
            self.path.unlink(missing_ok=True)
            self._clear()
            return None
        if not self._inbound and not self._outbound:
            return None
        a = ulaw_to_pcm16(bytes(self._inbound)).astype(np.int32)
        b = ulaw_to_pcm16(bytes(self._outbound)).astype(np.int32)
        n = max(len(a), len(b))
        mixed = np.pad(a, (0, n - len(a))) + np.pad(b, (0, n - len(b)))
        mixed = np.clip(mixed, -32768, 32767).astype(np.int16)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(pcm16_to_wav(mixed, TWILIO_RATE))
        self._clear()
        log.info("recording written call_id=%s", self.call_id)
        return str(self.path)

    def _clear(self) -> None:
        self._inbound.clear()
        self._outbound.clear()
