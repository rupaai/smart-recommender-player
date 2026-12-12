"""Refuses downloads that would overfill the media disk.

Two limits, both from `torrent:` in config.yaml:
  max_media_gb   cap on the media folders + download folder together (default 100; 0 = no cap)
  min_free_gb    free space that must remain on the disk afterwards (default 20; 0 = off)

In-progress downloads count at their full size, once: what they already wrote is in the
folder total, and what they still have to write is added on top.

Files are measured by the space they really take on the disk, not by their stated size.
The downloader creates a file at its final size straight away and fills it in as pieces
arrive, so a half-done 50 GB download says "50 GB" while it only holds what has arrived.
Counting the stated size made every unfinished download count twice.
"""

from __future__ import annotations

import os
import shutil
from typing import Any, Dict, Iterable, List, Optional

GB = 1024 ** 3
DEFAULT_MAX_MEDIA_GB = 100.0
DEFAULT_MIN_FREE_GB = 20.0


def used_bytes(st: os.stat_result) -> int:
    """Disk space a file really takes: its written blocks, never more than its stated size."""
    blocks = getattr(st, "st_blocks", None)
    if blocks is None:  # no block count on this system
        return st.st_size
    return min(st.st_size, blocks * 512)


def folder_size(path: str) -> int:
    """Disk space taken by regular files under `path` (0 if it doesn't exist)."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += used_bytes(os.lstat(os.path.join(root, name)))
            except OSError:
                pass
    return total


def media_bytes(folders: Iterable[str]) -> int:
    """Size of the given folders, counting a folder nested inside another once."""
    roots: List[str] = []
    for f in sorted({os.path.abspath(p) for p in folders if p}):
        if not any(f == r or f.startswith(r + os.sep) for r in roots):
            roots.append(f)
    return sum(folder_size(r) for r in roots)


def pending_bytes(downloads: Dict[Any, Dict[str, Any]], exclude_id: Any = None) -> int:
    """Bytes other active downloads still have to write."""
    pending = 0
    for key, d in downloads.items():
        if key == exclude_id or d.get("status") in ("error", "completed", "cancelled"):
            continue
        pending += max(0, int(d.get("total_size") or 0) - int(d.get("downloaded") or 0))
    return pending


def check_download(
    config: Dict[str, Any],
    incoming_bytes: int,
    downloads: Optional[Dict[Any, Dict[str, Any]]] = None,
    exclude_id: Any = None,
) -> Optional[str]:
    """Returns a plain-English reason to refuse, or None if the download fits.

    `incoming_bytes` is what this download still has to write (a resumed download's
    finished part is already in the folder total)."""
    tcfg = config.get("torrent", {}) or {}
    max_gb = float(tcfg.get("max_media_gb", DEFAULT_MAX_MEDIA_GB) or 0)
    min_free_gb = float(tcfg.get("min_free_gb", DEFAULT_MIN_FREE_GB) or 0)
    download_dir = tcfg.get("download_dir", "./downloads")
    folders = list(config.get("media_folders", []) or []) + [download_dir]

    other = pending_bytes(downloads or {}, exclude_id)
    if max_gb > 0:
        used = media_bytes(folders)
        projected = used + other + incoming_bytes
        if projected > max_gb * GB:
            return (
                f"Not enough room under your {max_gb:g} GB media limit: the library already uses {used / GB:.1f} GB"
                + (f", other downloads need {other / GB:.1f} GB more" if other else "")
                + f" and this download needs {incoming_bytes / GB:.1f} GB. The disk itself may still "
                f"have room; raise torrent.max_media_gb or delete something."
            )
    if min_free_gb > 0:
        probe = download_dir if os.path.isdir(download_dir) else os.path.dirname(os.path.abspath(download_dir))
        free = shutil.disk_usage(probe).free
        if free - other - incoming_bytes < min_free_gb * GB:
            return (
                f"Not enough room on the disk: {free / GB:.1f} GB is free"
                + (f", other downloads need {other / GB:.1f} GB more" if other else "")
                + f" and this download needs {incoming_bytes / GB:.1f} GB, but at least "
                f"{min_free_gb:g} GB must stay free (torrent.min_free_gb)."
            )
    return None
