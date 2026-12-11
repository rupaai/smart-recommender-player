"""
Northern Lights watched cleanup (services/media_cleanup.py)

Deletes a movie, or a whole show's episodes, when:
  * it is marked watched in Jellyfin by every person (northern_lights.people, or the one JELLYFIN_USER_ID
    viewer), or with `watched_by: any` by at least one of them,
  * the last of those watched it more than `days_after_watched` days ago,
  * nobody marked it, or its show, a favorite, nobody is part way through it, and it is on nobody's watchlist.

Shows go whole (`shows: whole_show`, the default): a show's episodes are only deleted once every episode of
it on the server passes the rules above, so the files stay while you are still watching it. `each_episode`
deletes each watched episode on its own, the old way.

Only files under the Movies and Shows folders are ever touched. The video goes together with the files next
to it that share its name (subtitles, .nfo), and folders left empty are removed. Then Jellyfin rescans.

    media_cleanup:
      enabled: true
      days_after_watched: 7
      watched_by: all     # all = everyone watched it; any = one of you is enough
      dry_run: true       # only list what would go (admin page and log); false = delete
      shows: whole_show   # whole_show = only once every episode on the server is watched; each_episode = one by one

The choosing (`pick`) and the deleting (`delete_files`) are plain functions, tested without Jellyfin.
"""

from __future__ import annotations

import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

DEFAULT_DAYS = 7
FIRST_RUN_DELAY = 10 * 60        # seconds after start, so a restart loop never deletes anything in a hurry
RUN_EVERY = 24 * 60 * 60
PLAYED_LIMIT = 5000


def settings(config: Dict[str, Any]) -> Dict[str, Any]:
    raw = config.get("media_cleanup") or {}
    try:
        days = float(raw.get("days_after_watched", DEFAULT_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    return {
        "enabled": bool(raw.get("enabled", False)),
        "days": max(1.0, days),             # never "delete the moment it ends"
        "dry_run": bool(raw.get("dry_run", True)),
        # "all": everyone watched it. "any": one person watched it is enough.
        "watched_by": "any" if str(raw.get("watched_by", "all")).strip().lower() == "any" else "all",
        # "whole_show": a show's episodes go together, once all of them are watched. "each_episode": one by one.
        "shows": "each_episode" if str(raw.get("shows", "whole_show")).strip().lower() == "each_episode"
                 else "whole_show",
    }


def parse_date(value: Any) -> Optional[datetime]:
    """Jellyfin's dates look like 2026-10-13T20:00:00.1234567Z (7 fraction digits, which Python refuses)."""
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def label(item: Dict[str, Any]) -> str:
    if item.get("Type") == "Episode":
        s, e = item.get("ParentIndexNumber"), item.get("IndexNumber")
        tag = f" S{int(s):02d}E{int(e):02d}" if isinstance(s, int) and isinstance(e, int) else ""
        return f"{item.get('SeriesName') or 'Show'}{tag}"
    year = item.get("ProductionYear")
    return f"{item.get('Name') or 'Movie'}" + (f" ({year})" if year else "")


def pick(
    played_per_person: Sequence[Sequence[Dict[str, Any]]],
    favorite_shows: Set[str],
    now: datetime,
    days: float,
    kept: Optional[Dict[str, int]] = None,
    watched_by: str = "all",
    in_progress: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """The items to delete. `played_per_person` holds, for each person, the Jellyfin items they have watched
    (with UserData). With watched_by "all" an item counts only when it is in every person's list; with "any"
    one person's list is enough, counted from the last of those who watched it. `favorite_shows` holds the
    favourite ids (shows, movies, episodes) of everyone. `in_progress` holds the ids someone has started and
    not finished: those always stay. `kept`, when given, counts why each other watched item stays (keys in
    KEPT_REASONS), so the report can say why nothing went."""
    if not played_per_person:
        return []
    per_person = [{str(it.get("Id")): it for it in items if it.get("Id")} for items in played_per_person]
    every_id: Dict[str, Dict[str, Any]] = {}
    for p in per_person:
        for item_id, item in p.items():
            every_id.setdefault(item_id, item)
    out: List[Dict[str, Any]] = []

    def keep(reason: str) -> None:
        if kept is not None:
            kept[reason] = kept.get(reason, 0) + 1

    for item_id, item in every_id.items():
        copies = [p.get(item_id) for p in per_person]
        if watched_by == "any":
            copies = [c for c in copies if c is not None]  # only the people who watched it
        data = [(c.get("UserData") or {}) if c else {} for c in copies]
        if any(c is None for c in copies) or not all(d.get("Played") for d in data):
            keep("not_everyone")                           # someone hasn't watched it
            continue
        if item_id in (in_progress or set()):
            keep("in_progress")                            # someone is part way through (a rewatch, say)
            continue
        if any(d.get("IsFavorite") for d in data) or item_id in favorite_shows \
                or str(item.get("SeriesId") or "") in favorite_shows:
            keep("favorite")
            continue
        dates = [parse_date(d.get("LastPlayedDate")) for d in data]
        if any(d is None for d in dates):
            keep("no_date")                                # no date, so 7 days can't be counted: keep it
            continue
        last = max(dates)
        if now - last < timedelta(days=days):
            keep("recent")
            continue
        if not item.get("Path"):
            keep("no_file")
            continue
        out.append({"id": item_id, "name": label(item), "path": item["Path"], "last_watched": last.isoformat(),
                    "series_id": str(item.get("SeriesId") or "") if item.get("Type") == "Episode" else ""})
    out.sort(key=lambda c: c["last_watched"])
    return out


def whole_shows(chosen: List[Dict[str, Any]], episodes_on_server: Sequence[Dict[str, Any]],
                kept: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
    """Keeps every episode of a show unless all of that show's episodes on the server are in `chosen`, so a
    show only goes once it is finished. `episodes_on_server` is every episode Jellyfin has a file for (any
    watched state). Movies pass through. Each episode held back this way counts as kept "show_not_finished"."""
    on_server: Dict[str, Set[str]] = {}
    for ep in episodes_on_server:
        series = str(ep.get("SeriesId") or "")
        if series and ep.get("Id") and ep.get("Path") and ep.get("LocationType") != "Virtual":
            on_server.setdefault(series, set()).add(str(ep["Id"]))
    picked: Dict[str, Set[str]] = {}
    for c in chosen:
        if c.get("series_id"):
            picked.setdefault(c["series_id"], set()).add(c["id"])
    finished = {s for s, got in picked.items() if on_server.get(s, set()) <= got}
    out = []
    for c in chosen:
        if c.get("series_id") and c["series_id"] not in finished:
            if kept is not None:
                kept["show_not_finished"] = kept.get("show_not_finished", 0) + 1
            continue
        out.append(c)
    return out


# Why a watched item was kept, in plain words for the admin page and the log.
KEPT_REASONS = {
    "not_everyone": "not watched by everyone yet",
    "favorite": "a favourite (or its show is)",
    "in_progress": "someone is part way through it",
    "watchlist": "on someone's watchlist",
    "recent": "watched too recently",
    "show_not_finished": "episodes of a show not finished yet",
    "no_date": "no watched date in Jellyfin",
    "no_file": "no file Jellyfin knows of",
    "outside": "file outside the Movies and Shows folders",
}


def kept_summary(kept: Dict[str, int]) -> str:
    """"12 not watched by everyone yet, 3 watched too recently" (biggest first), or "" when nothing was kept."""
    parts = sorted(kept.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{n} {KEPT_REASONS.get(k, k)}" for k, n in parts if n)


def _inside(path: str, roots: Iterable[str]) -> Optional[str]:
    """The root that `path` is inside (never the root itself), or None."""
    real = os.path.realpath(path)
    for root in roots:
        r = os.path.realpath(root)
        if real.startswith(r + os.sep):
            return r
    return None


def related_files(video: str, roots: Sequence[str]) -> List[Tuple[str, str]]:
    """(real path, known path) of the video and the files beside it that share its name (subtitles, .nfo).
    Empty when the video is outside the Movies and Shows folders, missing, or a link."""
    if not _inside(video, roots) or not os.path.isfile(video) or os.path.islink(video):
        return []
    folder = os.path.dirname(os.path.realpath(video))
    # Report each file under the path Jellyfin and the catalogue know it by, not its resolved one: a
    # symlinked media folder (or macOS's /var -> /private/var) would otherwise leave catalogue rows behind.
    known_folder = os.path.dirname(video)
    stem = os.path.splitext(os.path.basename(video))[0]
    out = []
    for name in sorted(os.listdir(folder)):
        full = os.path.join(folder, name)
        if (name == os.path.basename(video) or name.startswith(stem + ".")) and os.path.isfile(full) \
                and not os.path.islink(full):
            out.append((full, os.path.join(known_folder, name)))
    return out


def delete_files(video: str, roots: Sequence[str]) -> List[str]:
    """Deletes the video and the files beside it that share its name, then the folders left empty, up to
    (not including) the Movies or Shows folder. Refuses anything outside those folders. Returns what went."""
    root = _inside(video, roots)
    files = related_files(video, roots)
    if not root or not files:
        return []
    folder = os.path.dirname(os.path.realpath(video))
    removed: List[str] = []
    for full, known in files:
        os.remove(full)
        removed.append(known)
    while folder != root and folder.startswith(root + os.sep):
        try:
            os.rmdir(folder)                               # only succeeds when empty
        except OSError:
            break
        folder = os.path.dirname(folder)
    return removed


class MediaCleanup:
    """Runs the cleanup against Jellyfin. `playback` is JellyfinPlayback (its _request and resolve_user);
    `users` returns the configured Jellyfin users (an empty list = the default JELLYFIN_USER_ID user)."""

    def __init__(self, config: Dict[str, Any], playback: Any, users: Callable[[], List[str]], db: Any,
                 roots: Sequence[str], refresh: Callable[[], None],
                 profiles: Optional[Callable[[], List[int]]] = None):
        self.config = config
        self.playback = playback
        self.users = users
        self.db = db
        self.roots = [os.path.abspath(r) for r in roots]
        self.refresh = refresh
        self.profiles = profiles or (lambda: [])      # every person's ratings profile, for "Just me" watchlists
        self.last: Optional[Dict[str, Any]] = None
        self._lock = threading.Lock()

    def _user_ids(self) -> List[str]:
        raw = self.users()
        if not raw:
            return [self.playback._user_id()]
        return [self.playback.resolve_user(u, "northern_lights.people jellyfin_user_id") for u in raw]

    def _items(self, uid: str, filters: str, types: str) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"IncludeItemTypes": types, "Recursive": "true", "Fields": "Path",
                                  "EnableUserData": "true", "Limit": PLAYED_LIMIT}
        if filters:
            params["Filters"] = filters
        else:
            params["IsMissing"] = "false"              # every file on the server, watched or not
        data = self.playback._request("GET", f"/Users/{uid}/Items", params=params) or {}
        return list(data.get("Items") or [])

    def _drop_watchlisted(self, chosen: List[Dict[str, Any]], kept: Dict[str, int]) -> List[Dict[str, Any]]:
        """Keeps anything still on someone's watchlist in the app (shared or "Just me")."""
        if not chosen or self.db is None or not hasattr(self.db, "get_watch_later_ids"):
            return chosen
        sources = self.db.get_sources_by_paths([c["path"] for c in chosen])
        item_ids = {p: r["media_item_id"] for p, r in sources.items()}
        listed = self.db.get_watch_later_ids(list(set(item_ids.values())), self.profiles() or None)
        out = []
        for c in chosen:
            if item_ids.get(c["path"]) in listed:
                kept["watchlist"] = kept.get("watchlist", 0) + 1
            else:
                out.append(c)
        return out

    def public(self) -> Dict[str, Any]:
        s = settings(self.config)
        return {"enabled": s["enabled"], "dry_run": s["dry_run"], "days": s["days"], "watched_by": s["watched_by"],
                "shows": s["shows"], "last": self.last}

    def run_once(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        s = settings(self.config)
        now = now or datetime.now(timezone.utc)
        report: Dict[str, Any] = {"ran_at": now.isoformat(), "dry_run": s["dry_run"], "items": [], "error": None,
                                  "people": 0, "watched": 0, "kept": {}, "kept_text": ""}
        with self._lock:
            try:
                if not all(os.path.isdir(r) for r in self.roots):
                    raise RuntimeError("the Movies or Shows folder is missing")
                uids = self._user_ids()
                played = [self._items(u, "IsPlayed", "Movie,Episode") for u in uids]
                favorites = {str(it.get("Id")) for u in uids for it in self._items(u, "IsFavorite", "Series,Movie,Episode")}
                started = {str(it.get("Id")) for u in uids for it in self._items(u, "IsResumable", "Movie,Episode")}
                kept: Dict[str, int] = {}
                chosen = pick(played, favorites, now, s["days"], kept, s["watched_by"], started)
                chosen = self._drop_watchlisted(chosen, kept)
                if s["shows"] == "whole_show" and any(c.get("series_id") for c in chosen):
                    chosen = whole_shows(chosen, self._items(uids[0], "", "Episode"), kept)
                report["people"] = len(uids)
                report["watched"] = len({str(it.get("Id")) for items in played for it in items if it.get("Id")})
                gone: List[str] = []
                for c in chosen:
                    if not _inside(c["path"], self.roots):
                        kept["outside"] = kept.get("outside", 0) + 1
                        continue                           # Jellyfin points somewhere else: never touch it
                    entry = {"name": c["name"], "last_watched": c["last_watched"], "deleted": False}
                    if not s["dry_run"]:
                        try:
                            removed = delete_files(c["path"], self.roots)
                            entry["deleted"] = bool(removed)
                            gone.extend(removed)
                        except OSError as e:
                            entry["error"] = type(e).__name__
                    report["items"].append(entry)
                report["kept"] = kept
                report["kept_text"] = kept_summary(kept)
                if gone:
                    if self.db is not None:
                        self.db.remove_source_files(gone)
                    self.refresh()
            except Exception as e:                         # Jellyfin down, bad config: try again tomorrow
                report["error"] = str(e)
        self.last = report
        verb = "would delete" if s["dry_run"] else "deleted"
        names = ", ".join(i["name"] for i in report["items"]) or "nothing"
        why = f"; kept {report['kept_text']}" if report["kept_text"] else ""
        print(f"[Cleanup] {verb}: {names}{why}" + (f" (error: {report['error']})" if report["error"] else ""), flush=True)
        return report
