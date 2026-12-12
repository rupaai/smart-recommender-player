"""
Offline tests for the real-format check after a download (tests/test_video_check.py)

    uv run python tests/test_video_check.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.video_check import playback_warning  # noqa: E402

failures = []


def check(label, cond, detail=""):
    if cond:
        print(f"  ✅ {label}")
    else:
        print(f"  ❌ {label} {detail}")
        failures.append(label)


def probe(info):
    return lambda _path: info


# The Lord of the Rings copy of 2026-12-12: named x265, really 4K H.264 at 60 fps.
lotr = probe({"codec_name": "h264", "width": 3840, "height": 1608, "avg_frame_rate": "60/1", "r_frame_rate": "60/1"})
w = playback_warning("x.mkv", None, lotr)
check("4K H.264 at 60 fps is flagged, both reasons named", "4K in H.264" in w and "60 frames a second" in w, w)
check("4K HEVC at 24 fps is fine", playback_warning("x.mkv", None, probe(
    {"codec_name": "hevc", "width": 3840, "avg_frame_rate": "24000/1001"})) == "")
check("1080p H.264 is fine", playback_warning("x.mkv", None, probe(
    {"codec_name": "h264", "width": 1920, "avg_frame_rate": "24000/1001"})) == "")
w = playback_warning("x.mkv", None, probe({"codec_name": "hevc", "width": 3840, "avg_frame_rate": "0/0", "r_frame_rate": "60/1"}))
check("an unknown average rate falls back to the stream's rate", "60 frames" in w, w)
check("4K H.264 at 24 fps is still flagged", "4K in H.264" in playback_warning("x.mkv", None, probe(
    {"codec_name": "h264", "width": 3840, "avg_frame_rate": "24000/1001"})))
check("a file ffprobe can't read gives no warning", playback_warning("x.mkv", None, probe({})) == "")
cfg = {"hard_to_play": {"file_max_fps": 61, "file_4k_codecs": []}}
check("the limits come from the config", playback_warning("x.mkv", cfg, lotr) == "")

if failures:
    print(f"\n{len(failures)} failure(s)")
    sys.exit(1)
print("\nAll video check tests passed")
