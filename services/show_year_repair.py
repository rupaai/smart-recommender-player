"""
Puts episodes that were filed under an older show with the same name back on the right show
(services/show_year_repair.py).

Before 2026-12 a show file was attached to the first catalogue show with that name, and the old Download
tab filed downloads under it too. So Scrubs (2026) episodes could sit in the "Scrubs (2001)" folder with the
2001 show's details. Two ways to tell which show a file really is:

1. Its folder names another show: "Scrubs (2026)/Season 01/..." or "... [tmdbid-N]" while the file sits on
   Scrubs (2001) in the catalogue. Only the catalogue link is wrong (`relink_show_files_by_folder`).
2. The download it came from names another year: the download's link keeps the release name
   ("Scrubs.2026.S01E03..."), and the download is remembered (table `download_requests`). Its episodes, filed
   after it started, are moved on disk to the right show's folder (with their subtitles) and re-linked.

Runs at every start; quick, and does nothing once all is right. A show that is not in the catalogue yet is
looked up on TMDB (free). Nothing is deleted.
"""

from __future__ import annotations

import os
import re
import shutil
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from services.media_cleanup import _inside, related_files
from services.torrent_service import _parse_sxxeyy, _release_year, _show_folder_name

_PACK_RE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})(?![\d]|\s*[-._ ]?\s*e\d)|\bseason[\s._-]*(\d{1,2})\b")


def release_name(magnet: str, fallback: str = "") -> str:
    """The release name a magnet link carries (its `dn`), else the fallback."""
    try:
        dn = parse_qs(urlparse(magnet or "").query).get("dn")
    except ValueError:
        dn = None
    return (dn[0] if dn else "") or fallback


def release_episodes(name: str):
    """(season, episode or None) the release holds: one episode, or a whole season; None when unclear."""
    parsed = _parse_sxxeyy(name)
    if parsed:
        return parsed[0], parsed[1]
    m = _PACK_RE.search(name.replace(".", " "))
    if m:
        return int(m.group(1) or m.group(2)), None
    return None


class ShowYearRepair:
    """`db` the DatabaseManager, `tv_root` the Shows folder, `find_show(title, year)` our id for that show
    (added from TMDB when missing) or None, `refresh()` asks Jellyfin to rescan."""

    def __init__(self, db: Any, tv_root: str, find_show: Optional[Callable[[str, int], Optional[int]]] = None,
                 refresh: Optional[Callable[[], None]] = None):
        self.db = db
        self.tv_root = os.path.abspath(tv_root)
        self.find_show = find_show
        self.refresh = refresh

    def run(self) -> Dict[str, int]:
        relinked = self.db.relink_show_files_by_folder()
        moved = self.move_by_download_names()
        if (relinked or moved) and self.refresh:
            try:
                self.refresh()
            except Exception as e:  # noqa: BLE001
                print(f"[Library] Jellyfin rescan after the show repair failed ({e}).", flush=True)
        return {"relinked": relinked, "moved": moved}

    # ------------------------------------------------------------------
    def _target(self, item: Dict[str, Any], year: int) -> Optional[Dict[str, Any]]:
        with self.db.get_connection() as conn:
            target_id = self.db._find_title_item(conn.cursor(), item["title"], "tv", year)
        if not target_id and self.find_show:
            try:
                target_id = self.find_show(item["title"], year)
            except Exception as e:  # noqa: BLE001
                print(f"[Library] Could not look up {item['title']} ({year}) on TMDB ({e}).", flush=True)
        if not target_id or target_id == item["id"]:
            return None
        return self.db.get_item_by_id(target_id)

    def _misfiled(self, item_id: int, started_at: float, season: int, episode: Optional[int]) -> List[Dict[str, Any]]:
        sql = ("SELECT id, file_path, season_number, episode_number FROM media_sources WHERE media_item_id = ?"
               " AND season_number = ? AND created_at >= datetime(?, 'unixepoch', '-1 minute')")
        args: List[Any] = [item_id, season, float(started_at)]
        if episode is not None:
            sql += " AND episode_number = ?"
            args.append(episode)
        with self.db.get_connection() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def move_by_download_names(self) -> int:
        with self.db.get_connection() as conn:
            requests = [dict(r) for r in conn.execute(
                "SELECT movie_id, magnet, title, started_at FROM download_requests"
                " WHERE media_type = 'tv' AND movie_id IS NOT NULL ORDER BY started_at").fetchall()]
        moved = 0
        for req in requests:
            name = release_name(req["magnet"], req["title"])
            year = _release_year(name)
            item = self.db.get_item_by_id(req["movie_id"]) if year else None
            if not item or item.get("media_type") != "tv" or not item.get("release_year"):
                continue
            if abs(int(item["release_year"]) - year) <= 1:
                continue   # the download was for the right show
            which = release_episodes(name)
            if not which:
                continue
            files = self._misfiled(item["id"], req["started_at"], *which)
            if not files:
                continue
            target = self._target(item, year)
            if not target:
                print(f"[Library] '{name}' is {item['title']} ({year}), which isn't in the catalogue; left as is.",
                      flush=True)
                continue
            for src in files:
                if self._move(src, target):
                    moved += 1
        return moved

    def _move(self, src: Dict[str, Any], target: Dict[str, Any]) -> bool:
        path = src["file_path"]
        if not _inside(path, [self.tv_root]):
            return False
        title = re.sub(r'[\\/*?:"<>|]', "", target["title"]).strip()
        show = _show_folder_name(self.tv_root, title, target.get("release_year"), target.get("tmdb_id"))
        season_dir = os.path.join(self.tv_root, show, f"Season {int(src['season_number']):02d}")
        files = related_files(path, [self.tv_root])
        if not files:
            return False
        os.makedirs(season_dir, exist_ok=True)
        new_video = None
        for full, known in files:
            dest = os.path.join(season_dir, os.path.basename(known))
            if os.path.exists(dest):
                print(f"[Library] {dest} already exists; {known} left where it is.", flush=True)
                return False
        for full, known in files:
            dest = os.path.join(season_dir, os.path.basename(known))
            shutil.move(full, dest)
            if known == path:
                new_video = dest
        with self.db.get_connection() as conn:
            conn.execute("UPDATE media_sources SET media_item_id = ?, file_path = ?, jellyfin_id = NULL WHERE id = ?",
                         (target["id"], new_video or path, src["id"]))
        old_dir = os.path.dirname(path)
        for folder in (old_dir, os.path.dirname(old_dir)):
            try:
                os.rmdir(folder)   # only when left empty
            except OSError:
                break
        print(f"[Library] Moved {os.path.basename(path)} to {target['title']} ({target.get('release_year')}).",
              flush=True)
        return True

