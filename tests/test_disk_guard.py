"""
Offline tests for the download disk guard (services/disk_guard.py)

    uv run python tests/test_disk_guard.py
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.disk_guard import GB, check_download, media_bytes  # noqa: E402

failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ✅ {label}")
    else:
        print(f"  ❌ {label} {detail}")
        failures.append(label)


MB = 1024 ** 2
root = tempfile.mkdtemp()
movies = os.path.join(root, "Movies")
dl = os.path.join(root, "downloads")
os.makedirs(movies)
os.makedirs(dl)
with open(os.path.join(movies, "a.mkv"), "wb") as f:
    f.write(b"x" * (2 * MB))  # a finished file: really on the disk
# Sizes in MB: the limits take fractions of a GB.
cfg = {"media_folders": [movies, dl], "torrent": {"download_dir": dl, "max_media_gb": 10 * MB / GB, "min_free_gb": 0}}

print("media size")
check("nested/duplicate folders are counted once", media_bytes([movies, dl, movies]) == 2 * MB)
part = os.path.join(dl, "part.mkv")
with open(part, "wb") as f:  # the downloader makes the file at its final size and fills it in
    f.write(b"x" * MB)
    f.truncate(6 * MB)
check("an unfinished file counts what it holds, not its final size", media_bytes([dl]) == MB, media_bytes([dl]))

print("cap")
check("fits under the cap", check_download(cfg, 2 * MB) is None)
msg = check_download(cfg, 9 * MB)
check("over the cap is refused with a reason", bool(msg) and "media limit" in msg and "may still have room" in msg, msg)
busy = {7: {"status": "downloading", "total_size": 6 * MB, "downloaded": 1 * MB}}
# library 2 + written 1 + still to come 5 = 8; 3 more goes over 10, 2 more fits
check("in-progress downloads count in full", check_download(cfg, 3 * MB, busy) is not None)
check("in-progress downloads count only once", check_download(cfg, 2 * MB, busy) is None, check_download(cfg, 2 * MB, busy))
check("a download is not counted against itself", check_download(cfg, 4 * MB, busy, exclude_id=7) is None)
check("errored downloads are ignored", check_download(cfg, 4 * MB, {7: {"status": "error", "total_size": 6 * MB}}) is None)
cfg["torrent"]["max_media_gb"] = 0
check("max_media_gb 0 means no cap", check_download(cfg, 500 * GB) is None)

print("free space")
cfg["torrent"]["min_free_gb"] = 10 ** 9  # more free space than any disk has
msg = check_download(cfg, 1)
check("too little free space is refused", bool(msg) and "free" in msg, msg)

if failures:
    print(f"\n{len(failures)} failed")
    sys.exit(1)
print("\nall passed")
