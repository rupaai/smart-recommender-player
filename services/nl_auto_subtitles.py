"""
Automatic subtitles (services/nl_auto_subtitles.py): mars makes subtitles by itself for what has none.

Labiba's flow (2026-12-12): after a film or episode becomes available, with no trigger from us, mars checks
whether it has a subtitle in our language (`auto_subtitles.language`, English). Built into the video or in a
file next to it, either counts. When there is none, in the background, one item at a time:
1. It copies the film's sound (reading the disk gently, see `subtitle_sync.max_read_mb_per_second`) and writes
   down what is said with a time on every word (Whisper, services/nl_transcribe.py; translated into English when
   the film is in another language). That is saved as "<video>.eng.ai-subtitles.srt": "English · AI subtitles".
2. It downloads the best English subtitle from OpenSubtitles (through Jellyfin's plugin, as "Find subtitles"
   does) and matches each of its lines to the words heard (services/nl_subtitle_words.py). That is saved as
   "<video>.eng.ai-timed.srt": "English · AI-timed", human wording with this copy's timing. A poor match
   (under `min_matched_share` of the lines) is not saved; the AI subtitles stay.
3. Jellyfin is asked to look at the item again so the new tracks are listed.
We can watch meanwhile. The player asks `status()` and shows "making subtitles, about N min left", then
"subtitles ready" (static/nl/player.js). New items go first; older ones without subtitles are done a few each
night (`backlog_per_night`, inside `night_hours`). What was done is noted in <data>/subtitle-sync/auto/, so
nothing runs twice. Free: everything runs on mars. OpenSubtitles' own daily download limit still applies.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from services.media_cleanup import _inside, related_files
from services.nl_subtitle_sync import TEXT_SUBTITLE_EXTS, Tools, time_label
from services.nl_subtitle_words import (
    AI_SUBTITLES,
    AI_TIMED,
    ai_kind,
    align,
    file_language,
    lang3,
    lines_from_segments,
    to_srt,
    wrap,
)

PICTURE_CODECS = ("hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub", "dvb_subtitle", "xsub", "vobsub")


def settings(config: Dict[str, Any]) -> Dict[str, Any]:
    raw = config.get("auto_subtitles") or {}

    def number(key: str, default: float) -> float:
        try:
            value = float(raw.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if value >= 0 else default

    hours = raw.get("night_hours", [1, 7])
    if not (isinstance(hours, list) and len(hours) == 2 and all(isinstance(h, (int, float)) for h in hours)):
        hours = [1, 7]
    run_in = raw.get("run_in", ["prod"])
    return {
        "enabled": bool(raw.get("enabled", False)),
        "run_in": [str(e).strip() for e in run_in] if isinstance(run_in, list) else ["prod"],
        "language": str(raw.get("language") or "eng").strip().lower()[:3] or "eng",
        "model": str(raw.get("model") or "base"),
        "threads": int(number("threads", 3)) or 3,
        "new_days": number("new_days", 3),
        "check_minutes": number("check_minutes", 10) or 10,
        "night_hours": [int(hours[0]) % 24, int(hours[1]) % 24],
        "backlog_per_night": int(number("backlog_per_night", 6)),
        "transcribe_seconds_per_minute": number("transcribe_seconds_per_minute", 6.0),
        "min_matched_share": number("min_matched_share", 0.4),
        "download_subtitle": bool(raw.get("download_subtitle", True)),
        "first": [str(t).strip().lower() for t in (raw.get("first") or []) if str(t).strip()]
        if isinstance(raw.get("first"), list) else [],
    }


def subtitle_lines(path: str) -> List[Tuple[float, float, str]]:
    import pysubs2
    subs = pysubs2.load(path)
    return [(e.start / 1000.0, e.end / 1000.0, e.plaintext.strip()) for e in subs
            if not e.is_comment and e.end > e.start and e.plaintext.strip()]


def probe_streams(path: str) -> Dict[str, Any]:
    """{duration, audio: [languages], subtitles: [{codec, language}]} from ffprobe (it reads only the header)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name:stream_tags=language",
         "-of", "json", path], capture_output=True, text=True, timeout=60)
    data = json.loads(out.stdout or "{}")
    audio, subs = [], []
    for st in data.get("streams") or []:
        lang = ((st.get("tags") or {}).get("language") or "").lower()
        if st.get("codec_type") == "audio":
            audio.append(lang)
        elif st.get("codec_type") == "subtitle":
            subs.append({"codec": (st.get("codec_name") or "").lower(), "language": lang})
    try:
        duration = float((data.get("format") or {}).get("duration") or 0) or None
    except (TypeError, ValueError):
        duration = None
    return {"duration": duration, "audio": audio, "subtitles": subs}


FIRST_RUN_DELAY = 300          # seconds after start-up before the first look


def runs_here(cfg: Dict[str, Any], env: Optional[str] = None) -> bool:
    """On when enabled and, under Homelab, in one of `run_in` (dev and prod share the media folder, so only
    one of them should write subtitles there)."""
    env = (os.getenv("HOMELAB_ENV", "") if env is None else env).strip()
    return cfg["enabled"] and (not env or env in cfg["run_in"])


class AutoSubtitles:
    """`db` the DatabaseManager, `roots` the Movies and Shows folders, `data_dir` next to the database.
    `jellyfin` offers search(source, language) -> [results], download(source, result_id), refresh(source)."""

    def __init__(self, db: Any, roots: Sequence[str], data_dir: str, config: Dict[str, Any], jellyfin: Any,
                 transcriber: Any, heavy_lock: threading.Lock, read_cfg: Dict[str, Any],
                 tools: Optional[Tools] = None, probe: Callable[[str], Dict[str, Any]] = probe_streams,
                 clock: Callable[[], float] = time.time, now: Callable[[], datetime] = datetime.now,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.db = db
        self.roots = [os.path.abspath(r) for r in roots]
        self.dir = os.path.join(data_dir, "subtitle-sync")
        self.cfg = settings(config)
        self.read_cfg = read_cfg
        self.jellyfin = jellyfin
        self.transcriber = transcriber
        self.heavy = heavy_lock
        self.tools = tools or Tools()
        self.probe = probe
        self.clock = clock
        self.now = now
        self.sleep = sleep
        self.queue: List[Dict[str, Any]] = []
        self.current: Optional[Dict[str, Any]] = None
        self.recent: Dict[int, Dict[str, Any]] = {}          # source id -> finished job, for the "ready" popup
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._backlog_day: Optional[str] = None
        self._backlog_count = 0
        self._thread: Optional[threading.Thread] = None

    # --- where things are ---------------------------------------------------------------------------

    def _marker(self, source_id: int) -> str:
        return os.path.join(self.dir, "auto", f"{int(source_id)}.json")

    def transcript_path(self, source_id: int) -> str:
        return os.path.join(self.dir, "transcripts", f"{int(source_id)}.json")

    def _mark(self, source_id: int, state: str, message: str, files: Optional[List[str]] = None) -> None:
        path = self._marker(source_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"state": state, "message": message, "files": files or [],
                       "at": self.now().isoformat(timespec="seconds")}, f)

    def done_before(self, source_id: int) -> bool:
        return os.path.exists(self._marker(source_id))

    # --- does it need subtitles? --------------------------------------------------------------------

    def need(self, source: Dict[str, Any]) -> Tuple[bool, str, Dict[str, Any]]:
        """(needs subtitles, why, what ffprobe saw). A subtitle in our language inside the video (text or
        picture) or in a file next to it means no; an unlabelled one inside counts when all the sound is ours."""
        want = self.cfg["language"]
        if not _inside(source["file_path"], self.roots):
            return False, "outside the Movies and Shows folders", {}
        files = related_files(source["file_path"], self.roots)
        if not files:
            return False, "the video isn't on disk", {}
        video = os.path.realpath(source["file_path"])
        for full, _known in files:
            name = os.path.basename(full)
            if full != video and name.lower().endswith(TEXT_SUBTITLE_EXTS + (".sup", ".sub")):
                if ai_kind(name) or file_language(name) == want:
                    return False, f"has {name}", {}
        info = self.probe(video)
        sounds = {lang3(a) for a in info.get("audio") or [] if lang3(a)}
        for s in info.get("subtitles") or []:
            lang = lang3(s.get("language"))
            if lang == want or (not lang and sounds == {want}):
                return False, "has a subtitle inside the video", info
        return True, "no subtitle in our language", info

    # --- the queue ----------------------------------------------------------------------------------

    def _estimate(self, size: int, duration: Optional[float]) -> float:
        speed = self.read_cfg["read_mb_per_second"]
        if self.read_cfg.get("max_read_mb_per_second"):
            speed = min(speed, self.read_cfg["max_read_mb_per_second"])
        minutes = (duration or 3600.0) / 60.0
        return size / (speed * 1_000_000) + self.cfg["transcribe_seconds_per_minute"] * minutes + 40

    def enqueue(self, source_id: int, priority: int) -> bool:
        """Adds one item (priority 1 = new, 2 = older ones at night). False if it's queued, running or done."""
        with self._lock:
            if self.done_before(source_id) or any(j["source_id"] == source_id for j in self.queue) \
                    or (self.current and self.current["source_id"] == source_id):
                return False
            source = self.db.get_source(source_id)
            if not source:
                return False
            self.queue.append({"source_id": source_id, "priority": priority, "state": "waiting",
                               "estimate": self._estimate(int(source.get("file_size") or 0), None),
                               "step": "Waiting for its turn", "queued": self.clock()})
            self.queue.sort(key=lambda j: (j["priority"], j["queued"]))
        self._wake.set()
        return True

    def in_night(self) -> bool:
        a, b = self.cfg["night_hours"]
        h = self.now().hour
        return a <= h < b if a <= b else (h >= a or h < b)

    def scan(self) -> Dict[str, int]:
        """New items without our note go in the queue; at night, a few older ones too."""
        added = {"new": 0, "older": 0}
        with self.db.get_connection() as conn:
            fresh = [r["id"] for r in conn.execute(
                "SELECT id FROM media_sources WHERE created_at >= datetime('now', ?) ORDER BY created_at",
                (f"-{int(self.cfg['new_days'] * 24)} hours",))]
        for sid in fresh:
            added["new"] += self.enqueue(sid, 1)
        if self.in_night() and self.cfg["backlog_per_night"]:
            today = self.now().date().isoformat()
            if self._backlog_day != today:
                self._backlog_day, self._backlog_count = today, 0
            room = self.cfg["backlog_per_night"] - self._backlog_count
            if room > 0:
                with self.db.get_connection() as conn:
                    rows = conn.execute(
                        "SELECT s.id, LOWER(COALESCE(i.title, '')) AS title, s.season_number, s.episode_number"
                        " FROM media_sources s LEFT JOIN media_items i ON i.id = s.media_item_id"
                        " WHERE s.created_at < datetime('now', ?) ORDER BY s.created_at DESC",
                        (f"-{int(self.cfg['new_days'] * 24)} hours",)).fetchall()
                older = [r["id"] for r in self._backlog_order(rows)]
                for sid in older:
                    if room <= 0:
                        break
                    if self.done_before(sid):
                        continue
                    source = self.db.get_source(sid)
                    if not source:
                        continue
                    needed, why, _info = self.need(source)
                    if not needed:
                        self._mark(sid, "not_needed", why)
                        continue
                    if self.enqueue(sid, 2):
                        added["older"] += 1
                        self._backlog_count += 1
                        room -= 1
        return added

    def _backlog_order(self, rows: List[Any]) -> List[Any]:
        """Titles named in `first` go first, in that order, episodes in order; the rest newest first."""
        first = self.cfg.get("first") or []

        def key(pair: Tuple[int, Any]) -> Tuple[int, int, int, int]:
            n, r = pair
            rank = first.index(r["title"]) if r["title"] in first else len(first)
            if rank < len(first):
                return (rank, r["season_number"] or 0, r["episode_number"] or 0, n)
            return (rank, 0, 0, n)

        return [r for _n, r in sorted(enumerate(rows), key=key)]

    def _next(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            for j in self.queue:
                if j["priority"] == 1 or self.in_night():
                    self.queue.remove(j)
                    self.current = j
                    return j
        return None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="auto-subtitles")
            self._thread.start()

    def _loop(self) -> None:
        while True:
            job = self._next()
            if job is None:
                self._wake.wait(60)
                self._wake.clear()
                continue
            try:
                self.run(job)
            except Exception as e:                          # never stop the worker
                print(f"[AutoSubs] {job['source_id']} error: {type(e).__name__}: {e}", flush=True)
                self._finish(job, "failed", "Mars couldn't make subtitles for this one.")

    # --- the player's popups ------------------------------------------------------------------------

    def status(self, source_id: int) -> Optional[Dict[str, Any]]:
        """What the player shows for this item: waiting / working (time left) / done (what was made), or None."""
        with self._lock:
            ahead = 0.0
            if self.current:
                left = max(0.0, self.current.get("started", self.clock()) + self.current["estimate"] - self.clock())
                if self.current["source_id"] == source_id:
                    return self._public(self.current, left)
                ahead += left
            for j in self.queue:
                if j["source_id"] == source_id:
                    if j["priority"] == 2 and not self.in_night():
                        return None                          # an older item waits for the night: no popup
                    return self._public(j, ahead + j["estimate"])
                ahead += j["estimate"]
            done = self.recent.get(source_id)
            return self._public(done, None) if done else None

    def _public(self, job: Dict[str, Any], left: Optional[float]) -> Dict[str, Any]:
        return {"source_id": job["source_id"], "state": job["state"], "step": job.get("step"),
                "seconds_left": round(left) if left is not None else None,
                "time_left": time_label(left) if left is not None else None,
                "message": job.get("message"), "files": job.get("files") or [],
                "finished": job.get("finished")}

    # --- doing one item -----------------------------------------------------------------------------

    def _finish(self, job: Dict[str, Any], state: str, message: str) -> None:
        job["state"] = state
        job["message"] = message
        job["finished"] = self.clock()
        with self._lock:
            if self.current is job:
                self.current = None
            if state in ("done", "failed"):
                self.recent[job["source_id"]] = job
        self._mark(job["source_id"], state, message, job.get("files"))
        took = round(self.clock() - job.get("started", self.clock()))
        print(f"[AutoSubs] {job['source_id']}: {state} after {took} s. {message}", flush=True)

    def run(self, job: Dict[str, Any]) -> None:
        sid = job["source_id"]
        source = self.db.get_source(sid)
        if not source:
            self._finish(job, "skipped", "The file is gone.")
            return
        needed, why, info = self.need(source)
        if not needed:
            self._finish(job, "not_needed", why)
            return
        video = os.path.realpath(source["file_path"])
        size = os.path.getsize(video)
        duration = info.get("duration")
        job.update(state="working", step="Waiting for mars to finish another job", started=self.clock(),
                   estimate=self._estimate(size, duration))
        want = self.cfg["language"]
        stem = os.path.splitext(video)[0]
        made: List[str] = []
        with self.heavy:
            job["started"] = self.clock()
            job["step"] = "Listening to the film"
            transcript = self._transcript(sid, video, size, duration, info)
            spoken = lang3(transcript.get("language"))
            # 1. AI subtitles from what was heard (translated into our language when it is spoken in another)
            lines = lines_from_segments([tuple(s) for s in transcript["segments"]], [tuple(w) for w in transcript["words"]])
            if not lines:
                self._finish(job, "failed", "Mars heard no talking in this one, so it made no subtitles.")
                return
            ai_path = f"{stem}.{want}.{AI_SUBTITLES}.srt"
            self._write(ai_path, to_srt([(s, e, wrap(t)) for s, e, t in lines]))
            made.append(os.path.basename(ai_path))
            job["files"] = list(made)
            self.jellyfin.refresh(source)
            # 2. a human subtitle from OpenSubtitles, matched to the words heard
            note = ""
            if self.cfg["download_subtitle"]:
                job["step"] = "Matching a downloaded subtitle"
                note = self._matched(source, video, stem, want, spoken, transcript, ai_path, made)
            job["files"] = list(made)
        self.jellyfin.refresh(source)
        timed = any(ai_kind(n) == "timed" for n in made)
        message = ("English subtitles are ready: a downloaded subtitle matched to this copy, and AI subtitles."
                   if timed else "AI subtitles are ready." + (f" {note}" if note else ""))
        self._finish(job, "done", message)

    def _transcript(self, sid: int, video: str, size: int, duration: Optional[float], info: Dict[str, Any]) -> Dict[str, Any]:
        """The whole film's words, made once and kept (Fix timing reuses it)."""
        path = self.transcript_path(sid)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        want = self.cfg["language"]
        sounds = {lang3(a) for a in info.get("audio") or [] if lang3(a)}
        translate = bool(sounds) and want not in sounds and want == "eng"
        tmp = tempfile.mkdtemp(prefix="nl-autosubs-")
        try:
            wav = os.path.join(tmp, "sound.wav")
            cap = self.read_cfg.get("max_read_mb_per_second") or 0
            rate = max(1.0, cap * 1_000_000 / (size / duration)) if cap and duration and size else None
            budget = max(1800.0, self._estimate(size, duration) * 4)
            self.tools.extract_audio(video, wav, None, rate, budget)
            result = self.transcriber.run(wav, os.path.join(tmp, "t.json"), translate, budget)
            if translate:
                result["translated_from"] = sorted(sounds)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(result, f)
        return result

    def _matched(self, source: Dict[str, Any], video: str, stem: str, want: str, spoken: str,
                 transcript: Dict[str, Any], ai_path: str, made: List[str]) -> str:
        """Downloads the best subtitle and saves it matched to this copy. Returns a note when it couldn't."""
        folder = os.path.dirname(video)
        before = set(os.listdir(folder))
        try:
            results = self.jellyfin.search(source, want)
        except Exception as e:
            print(f"[AutoSubs] {source['id']}: subtitle search failed: {e}", flush=True)
            return "No subtitle could be downloaded to match."
        if not results:
            return "OpenSubtitles had none to match."
        try:
            self.jellyfin.download(source, results[0]["id"])
        except Exception as e:
            print(f"[AutoSubs] {source['id']}: subtitle download failed: {e}", flush=True)
            return "No subtitle could be downloaded to match."
        base = os.path.basename(stem)
        new = []
        for _ in range(30):                                  # Jellyfin writes the file a moment later
            new = [n for n in os.listdir(folder) if n not in before and n.startswith(base + ".")
                   and n.lower().endswith(TEXT_SUBTITLE_EXTS) and not ai_kind(n)]
            if new:
                break
            self.sleep(2)
        if not new:
            return "The downloaded subtitle didn't appear."
        downloaded = os.path.join(folder, sorted(new)[0])
        lines = subtitle_lines(downloaded)
        if spoken == want and not transcript.get("translated"):
            result = align(lines, [tuple(w) for w in transcript["words"]])
            share = result["share"]
            timed = result["lines"]
        else:                                                # other language spoken: match to the AI subtitles' timing
            timed, share = self._match_by_timing(downloaded, ai_path)
        if not timed or share < self.cfg["min_matched_share"]:
            print(f"[AutoSubs] {source['id']}: downloaded subtitle matched {round(share * 100)}% of lines; not kept", flush=True)
            return "The downloaded subtitle didn't match this copy well enough."
        out = f"{stem}.{want}.{AI_TIMED}.srt"
        self._write(out, to_srt(timed))
        made.append(os.path.basename(out))
        print(f"[AutoSubs] {source['id']}: matched {round(share * 100)}% of {len(lines)} lines -> {os.path.basename(out)}", flush=True)
        return ""

    def _match_by_timing(self, downloaded: str, reference: str) -> Tuple[List[Tuple[float, float, str]], float]:
        tmp = tempfile.mkdtemp(prefix="nl-autosubs-")
        try:
            out = os.path.join(tmp, "out.srt")
            code, log = self.tools.sync(reference, downloaded, out, 600)
            if code != 0 or not os.path.exists(out) or "leaving subtitles unmodified" in " ".join(log.split()):
                return [], 0.0
            return subtitle_lines(out), 1.0
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @staticmethod
    def _write(path: str, text: str) -> None:
        tmp = path + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
