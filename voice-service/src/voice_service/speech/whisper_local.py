"""Local faster-whisper STT for the benchmark (no API, $0), via a worker process.

The model runs in a separate virtual environment (WHISPER_PYTHON) through
`whisper_worker.py`, so faster-whisper/CTranslate2 never enter the agent's
environment. The worker loads the model once; its load time, per-clip CPU time
and memory are kept on this object so the benchmark can report them apart from
transcription time. Multilingual models only (no `.en`), task transcribe.
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from voice_service.audio import pcm16_to_wav, resample, wav_to_pcm16
from voice_service.config import Settings

WORKER = Path(__file__).with_name("whisper_worker.py")


class WhisperError(RuntimeError):
    pass


def default_python() -> str:
    venv = Path(".venv-whisper")
    return str(venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python"))


def whisper_python(settings: Settings) -> Path:
    return Path(settings.whisper_python or default_python())


class WhisperLocalSTT:
    def __init__(self, settings: Settings, vocabulary: list[str] | None = None) -> None:
        if settings.whisper_model.endswith(".en"):
            raise WhisperError(
                "English-only .en models can't transcribe Uzbek; use a multilingual one"
            )
        self._settings = settings
        self.vocabulary = vocabulary or []
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self.load_s: float | None = None
        self.peak_rss_mb = 0.0
        self.cpu_s = 0.0
        self.cpu_total_s: float | None = None

    async def _start(self) -> None:
        s = self._settings
        args = [
            str(whisper_python(s)),
            str(WORKER),
            "--model",
            s.whisper_model,
            "--device",
            s.whisper_device,
            "--compute-type",
            s.whisper_compute_type,
        ]
        if s.whisper_download_root:
            args += ["--download-root", s.whisper_download_root]
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except OSError as e:
            raise WhisperError(f"faster-whisper worker didn't start ({e})") from e
        ready = await self._read(self._settings.whisper_load_timeout_s)
        if ready.get("event") != "ready":
            raise WhisperError(f"faster-whisper worker failed to load: {ready}")
        self.load_s = ready["load_s"]
        self.peak_rss_mb = max(self.peak_rss_mb, ready.get("rss_mb", 0.0))

    async def _read(self, timeout: float) -> dict:
        assert self._proc and self._proc.stdout
        try:
            line = await asyncio.wait_for(self._proc.stdout.readline(), timeout)
        except TimeoutError as e:
            self._proc.kill()
            raise WhisperError(f"faster-whisper: no answer in {timeout:.0f} s") from e
        if not line:
            raise WhisperError("faster-whisper worker exited (is WHISPER_PYTHON set up?)")
        return json.loads(line.decode("utf-8"))

    async def _ask(self, request: dict, timeout: float) -> dict:
        assert self._proc and self._proc.stdin
        self._proc.stdin.write((json.dumps(request) + "\n").encode())
        await self._proc.stdin.drain()
        return await self._read(timeout)

    async def transcribe(self, wav: bytes, language: str) -> str:
        async with self._lock:
            if self._proc is None:
                await self._start()
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "clip.wav"
                samples, rate = wav_to_pcm16(wav)
                path.write_bytes(pcm16_to_wav(resample(samples, rate, 16000), 16000))
                reply = await self._ask(
                    {
                        "path": str(path),
                        "language": language,
                        "hotwords": " ".join(self.vocabulary) or None,
                    },
                    self._settings.whisper_timeout_s,
                )
        self.cpu_s += reply.get("cpu_s", 0.0)
        self.peak_rss_mb = max(self.peak_rss_mb, reply.get("rss_mb", 0.0))
        if "error" in reply:
            raise WhisperError(f"faster-whisper: {reply['error']}")
        return reply.get("text", "")

    async def close(self) -> None:
        if self._proc is None or self._proc.returncode is not None:
            return
        try:
            bye = await self._ask({"quit": True}, 30)
            self.peak_rss_mb = max(self.peak_rss_mb, bye.get("peak_rss_mb", 0.0))
            self.cpu_total_s = bye.get("cpu_total_s")
        except WhisperError:
            pass
        await self._proc.wait()
