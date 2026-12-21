"""faster-whisper worker, run by its own Python (WHISPER_PYTHON), not imported.

faster-whisper and CTranslate2 live in a separate virtual environment so the
agent's environment stays small. This script imports nothing from voice_service.

Protocol, one JSON object per line:
  argv: --model small --device cpu --compute-type int8 [--download-root DIR]
  out:  {"event": "ready", "load_s": 3.2, "rss_mb": 410.0}
  in:   {"path": "C:/.../c01.wav" (16 kHz mono PCM16), "language": "uz",
         "hotwords": "factoring RTS" | null}
  out:  {"text": "...", "seconds": 1.9, "cpu_s": 7.4, "rss_mb": 520.0, "language": "uz"}
  in:   {"quit": true}
  out:  {"event": "bye", "peak_rss_mb": 600.0, "cpu_total_s": 80.1}

Always task="transcribe" (never translate) and no initial_prompt: English
terms inside Uzbek speech stay as spoken, and no reference text reaches the model.
"""

import argparse
import json
import sys
import time


def read_wav(path: str):
    """16 kHz mono PCM16 WAV as float32, decoded here rather than by PyAV
    (faster-whisper's own decoder breaks on some PyAV releases)."""
    import wave

    import numpy as np

    with wave.open(path) as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError("expected 16 kHz mono 16-bit WAV")
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    return pcm.astype(np.float32) / 32768.0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="small")
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--compute-type", default="int8")
    parser.add_argument("--download-root", default=None)
    parser.add_argument("--threads", type=int, default=0)
    args = parser.parse_args()

    import psutil
    from faster_whisper import WhisperModel

    proc = psutil.Process()
    peak = proc.memory_info().rss
    started = time.monotonic()
    model = WhisperModel(
        args.model,
        device=args.device,
        compute_type=args.compute_type,
        download_root=args.download_root,
        cpu_threads=args.threads,
    )
    peak = max(peak, proc.memory_info().rss)
    print(
        json.dumps(
            {"event": "ready", "load_s": time.monotonic() - started, "rss_mb": peak / 2**20}
        ),
        flush=True,
    )

    for line in sys.stdin:
        req = json.loads(line)
        if req.get("quit"):
            break
        cpu0, t0 = proc.cpu_times(), time.monotonic()
        try:
            segments, info = model.transcribe(
                read_wav(req["path"]),
                language=req.get("language"),
                task="transcribe",
                beam_size=5,
                vad_filter=False,
                condition_on_previous_text=False,
                hotwords=req.get("hotwords") or None,
            )
            text = " ".join(s.text.strip() for s in segments).strip()
            reply = {"text": text, "language": info.language}
        except Exception as e:  # reported back per clip
            reply = {"error": f"{type(e).__name__}: {e}"[:300]}
        cpu1 = proc.cpu_times()
        peak = max(peak, proc.memory_info().rss)
        reply.update(
            seconds=time.monotonic() - t0,
            cpu_s=(cpu1.user - cpu0.user) + (cpu1.system - cpu0.system),
            rss_mb=proc.memory_info().rss / 2**20,
        )
        print(json.dumps(reply, ensure_ascii=False), flush=True)

    cpu = proc.cpu_times()
    print(
        json.dumps(
            {"event": "bye", "peak_rss_mb": peak / 2**20, "cpu_total_s": cpu.user + cpu.system}
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
