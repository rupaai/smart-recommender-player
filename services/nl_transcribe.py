"""
Speech to text on mars (services/nl_transcribe.py): what is said in a film, with a time on every word.

Used by automatic subtitles (services/nl_auto_subtitles.py) and "Fix timing" (services/nl_subtitle_sync.py).
The model is Whisper, run by faster-whisper (free, MIT licence) on mars's processor; nothing leaves the house
and nothing is paid. The model files (about 150 MB for "base") are downloaded once from Hugging Face into
<data>/whisper-models.

Each run is its own process (`python -m services.nl_transcribe ...`), started at low priority, so its memory
is given back when it ends and the app and Jellyfin keep the processor first.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any, Dict, Optional


def installed() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("faster_whisper") is not None
    except (ImportError, ValueError):
        return False


class Transcriber:
    """`model` (tiny, base, small...), `threads` (processor cores to use), `model_dir` where the model is kept."""

    def __init__(self, model: str = "base", threads: int = 3, model_dir: str = "", nice: int = 10) -> None:
        self.model = model
        self.threads = max(1, int(threads))
        self.model_dir = model_dir
        self.nice = nice

    def available(self) -> bool:
        return installed()

    def run(self, wav: str, out_json: str, translate: bool, timeout: float) -> Dict[str, Any]:
        """Transcribes `wav` (16 kHz mono) in a child process; returns {language, duration, words, segments}.
        `translate`: write English whatever the spoken language (Whisper can only translate into English)."""
        cmd = [sys.executable, "-m", "services.nl_transcribe", wav, out_json, "--model", self.model,
               "--threads", str(self.threads)]
        if self.model_dir:
            cmd += ["--model-dir", self.model_dir]
        if translate:
            cmd.append("--translate")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        nice = self.nice

        def lower_priority() -> None:                       # runs in the child, before Python starts
            try:
                os.nice(nice)
            except OSError:
                pass

        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=root,
                              preexec_fn=lower_priority if os.name == "posix" else None)
        if done.returncode != 0 or not os.path.exists(out_json):
            raise RuntimeError("transcribe: " + " ".join((done.stderr or "").split())[-400:])
        with open(out_json, encoding="utf-8") as f:
            return json.load(f)


def transcribe(wav: str, model: str, threads: int, model_dir: Optional[str], translate: bool) -> Dict[str, Any]:
    """The child process's work: faster-whisper with word times and its own speech filter (skips music)."""
    from faster_whisper import WhisperModel

    m = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=threads,
                     download_root=model_dir or None)
    segments, info = m.transcribe(wav, task="translate" if translate else "transcribe", beam_size=1,
                                  word_timestamps=True, vad_filter=True, condition_on_previous_text=False)
    segs, words = [], []
    for s in segments:
        segs.append([round(s.start, 3), round(s.end, 3), s.text.strip()])
        for w in s.words or []:
            words.append([round(w.start, 3), round(w.end, 3), w.word])
    return {"language": info.language, "duration": info.duration, "translated": translate,
            "model": model, "segments": segs, "words": words}


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="Speech to text with word times (faster-whisper).")
    p.add_argument("wav")
    p.add_argument("out_json")
    p.add_argument("--model", default="base")
    p.add_argument("--threads", type=int, default=3)
    p.add_argument("--model-dir", default="")
    p.add_argument("--translate", action="store_true")
    a = p.parse_args(argv)
    result = transcribe(a.wav, a.model, a.threads, a.model_dir, a.translate)
    tmp = a.out_json + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(result, f)
    os.replace(tmp, a.out_json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
