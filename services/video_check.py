"""Does a downloaded video play smoothly on the TV? (services/video_check.py)

Release names can lie: on 2026-12-12 a Lord of the Rings copy named "x265" was really 4K H.264 at 60 frames a
second, which the TV's chip can't decode in time (Playback info: 50 s loaded, dropped frames climbing). The
"Best pick" only sees names (`torrent_ranking.hard_to_play`), so after a download lands its real format is read
with ffprobe (header only, a fraction of a second) and the Downloads row says when the TV will struggle.

Limits live in config.yaml under `torrent_ranking.hard_to_play`: `file_4k_codecs` (codecs the TV can't decode
in 4K), `file_4k_width` (from this many pixels wide a video counts as 4K) and `file_max_fps`.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any, Callable, Dict, Optional

DEFAULTS = {"file_4k_codecs": ["h264"], "file_4k_width": 3000, "file_max_fps": 31}

CODEC_NAMES = {"h264": "H.264", "mpeg2video": "MPEG-2", "vc1": "VC-1", "mpeg4": "MPEG-4"}


def probe_video(path: str) -> Dict[str, Any]:
    """The first video stream's codec, width and frame rate, from ffprobe. {} when it can't be read."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,width,height,avg_frame_rate,r_frame_rate", "-of", "json", path],
            capture_output=True, text=True, timeout=60)
        streams = (json.loads(out.stdout or "{}").get("streams") or [])
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return streams[0] if streams else {}


def _fps(value: Any) -> float:
    try:
        num, _, den = str(value or "").partition("/")
        return float(num) / float(den or 1) if float(den or 1) else 0.0
    except ValueError:
        return 0.0


def settings(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rule = dict(DEFAULTS)
    rule.update({k: v for k, v in ((cfg or {}).get("hard_to_play") or {}).items() if k in DEFAULTS})
    return rule


def playback_warning(path: str, cfg: Optional[Dict[str, Any]] = None,
                     probe: Callable[[str], Dict[str, Any]] = probe_video) -> str:
    """A plain sentence when the TV can't play this video smoothly, else "". `cfg` is the torrent_ranking block."""
    rule = settings(cfg)
    info = probe(path) or {}
    codec = str(info.get("codec_name") or "").lower()
    width = int(info.get("width") or 0)
    fps = _fps(info.get("avg_frame_rate")) or _fps(info.get("r_frame_rate"))
    problems = []
    if width >= int(rule["file_4k_width"]) and codec in [str(c).lower() for c in rule["file_4k_codecs"]]:
        problems.append(f"4K in {CODEC_NAMES.get(codec, codec.upper())}")
    if fps > float(rule["file_max_fps"]):
        problems.append(f"{round(fps)} frames a second")
    if not problems:
        return ""
    return ("This copy is " + " at ".join(problems) + ", so it may stutter on the TV. "
            "A copy in HEVC (x265) at the film's normal speed will play smoothly.")
