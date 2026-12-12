"""
Fix subtitle timing (services/nl_subtitle_sync.py): the "Fix timing" row in the player's Subtitle settings.

Labiba, 2026-12-11: a downloaded subtitle that is a few seconds off should be fixable without guessing + and −,
but only when she asks, with a time estimate, and running in the background while she keeps watching.

How it works: mars listens to the start of the film (the person picks how much: 10 or 20 minutes, or the whole
film) and finds when people talk, then slides the subtitle file so its lines start when the talking does. This
is ffsubsync (free, MIT licence, runs on mars's processor; https://github.com/smacke/ffsubsync). It fixes a
subtitle that is off by a steady amount and one made for a different speed version of the film (25 vs 23.976
frames a second). When it can't find a clear match it changes nothing.

Steps (all on mars, the player only asks and shows the result):
1. ffmpeg copies the sound of the chosen stretch into a small 16 kHz file. It reads the film no faster than
   `max_read_mb_per_second`, so a film playing from the same disk is not starved.
2. ffsubsync turns that sound into a "someone is talking / quiet" timeline (every 10 ms), turns the subtitle
   into a "line showing / no line" timeline, and slides one over the other to find where they overlap most
   (and tries the usual speed differences). It gives up on a weak match or a shift over 30 s.
3. Our own check: the share of the subtitle's line time that has talking under it, before and after
   (`speech_match`). The fix is kept only if that share goes up. The player shows both numbers.

Only subtitle files next to the video (downloaded ones) can be fixed: subtitles inside the video file are
already in time. Only text formats (.srt, .ass, .ssa, .vtt). The first original is kept in
<data>/subtitle-sync/backups, so "Undo timing fix" can bring it back. One fix runs at a time.

How long it takes is mostly reading the film from the disk (mars's SSD sits on a USB 2 cable, about 35 MB/s),
so an estimate is: bytes read / read speed + a little listening work. The numbers are in `subtitle_sync:` in
config.yaml.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from services.media_cleanup import _inside, related_files
from services.nl_subtitle_words import ai_kind, align, file_language, lang3, to_srt

TEXT_SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".vtt")
_OFFSET = re.compile(r"offset seconds:\s*(-?\d+(?:\.\d+)?)")
_SCALE = re.compile(r"framerate scale factor:\s*(\d+(?:\.\d+)?)")
_UNMODIFIED = "leaving subtitles unmodified"
# ffsubsync's command-line entry point, started with this Python so it uses the app's own packages.
_FFSUBSYNC = "import sys; from ffsubsync import main; sys.argv[0] = 'ffsubsync'; sys.exit(main())"


def settings(config: Dict[str, Any]) -> Dict[str, Any]:
    raw = config.get("subtitle_sync") or {}

    def number(key: str, default: float) -> float:
        try:
            value = float(raw.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if value >= 0 else default

    choices = raw.get("choices_minutes", [10, 20, 0])
    if not isinstance(choices, list):
        choices = [10, 20, 0]
    clean: List[int] = []
    for c in choices:
        try:
            m = int(c)
        except (TypeError, ValueError):
            continue
        if m >= 0 and m not in clean:
            clean.append(m)
    return {
        "enabled": bool(raw.get("enabled", True)),
        "choices_minutes": clean or [10, 20, 0],
        "read_mb_per_second": number("read_mb_per_second", 35.0) or 35.0,
        # The fix reads no faster than this, so a film playing from the same disk keeps enough room (0 = no cap).
        "max_read_mb_per_second": number("max_read_mb_per_second", 20.0),
        "work_seconds_per_minute": number("work_seconds_per_minute", 3.0),
        "start_seconds": number("start_seconds", 10.0),
        # Speech to text: processor seconds per minute of sound, and the share of lines that must match.
        "transcribe_seconds_per_minute": number("transcribe_seconds_per_minute", 6.0),
        "min_matched_share": number("min_matched_share", 0.4),
    }


def time_label(seconds: float) -> str:
    """A rough wait in plain words: "under a minute", "about 1 min", "about 40 min", "about 1 h 20 min"."""
    s = max(0.0, float(seconds))
    if s < 50:
        return "under a minute"
    minutes = max(1, int(round(s / 60)))
    if minutes < 60:
        return f"about {minutes} min"
    h, m = divmod(minutes, 60)
    return f"about {h} h" + (f" {m} min" if m else "")


def estimate_seconds(file_bytes: int, duration: Optional[float], listen_minutes: int, cfg: Dict[str, Any]) -> float:
    """How long a fix should take: reading that part of the file, then the listening work, plus a start-up cost.
    listen_minutes 0 = the whole film. Without a known duration, guess two hours."""
    total = float(duration) if duration and duration > 0 else 7200.0
    listen = total if listen_minutes <= 0 else min(total, listen_minutes * 60.0)
    share = listen / total
    speed = cfg["read_mb_per_second"]
    if cfg.get("max_read_mb_per_second"):
        speed = min(speed, cfg["max_read_mb_per_second"])
    read = file_bytes * share / (speed * 1_000_000)
    work = cfg["work_seconds_per_minute"] * listen / 60.0
    return read + work + cfg["start_seconds"]


def parse_result(output: str) -> Dict[str, Any]:
    """What ffsubsync did, from its log: {changed, offset_seconds, scale}."""
    flat = " ".join(output.split())
    offset = _OFFSET.findall(flat)
    scale = _SCALE.findall(flat)
    return {
        "changed": _UNMODIFIED not in flat,
        "offset_seconds": float(offset[-1]) if offset else None,
        "scale": float(scale[-1]) if scale else None,
    }


def pct(share: float) -> str:
    return f"{round(share * 100)}%"


def result_message(result: Dict[str, Any]) -> str:
    """The sentence the player shows when a fix finishes."""
    if result.get("worse"):
        return "The fix didn't match the voices better, so the subtitle wasn't changed. Use + or − instead."
    if not result.get("changed"):
        return "Couldn't find a clear match with the voices, so the subtitle wasn't changed. Use + or − instead."
    parts = []
    offset = result.get("offset_seconds")
    if offset is not None and abs(offset) >= 0.05:
        parts.append(f"moved {abs(offset):.1f} s {'earlier' if offset < 0 else 'later'}")
    scale = result.get("scale")
    if scale is not None and abs(scale - 1.0) >= 0.001:
        parts.append("matched to this version's speed")
    if not parts:
        return "Timing checked: it already matched the voices."
    return "Subtitle timing fixed: " + " and ".join(parts) + "."


def words_message(result: Dict[str, Any]) -> str:
    """The sentence after a word-by-word fix."""
    parts = [f"Subtitle timing fixed: {pct(result['share'])} of its lines matched the words heard"]
    shifts = result.get("shifts") or []
    if len(shifts) == 2 and abs(shifts[1] - shifts[0]) >= 1.0:
        parts.append(f"lines moved between {abs(shifts[0]):.1f} s and {abs(shifts[1]):.1f} s")
    elif shifts and abs(shifts[0]) >= 0.05:
        parts.append(f"moved {abs(shifts[0]):.1f} s {'earlier' if shifts[0] < 0 else 'later'}")
    if result.get("dropped"):
        parts.append(f"{result['dropped']} lines from scenes this copy doesn't have were taken out")
    return "; ".join(parts) + "."


def probe_duration(path: str) -> Optional[float]:
    """The film's length in seconds (ffprobe reads only the file's header), or None."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        )
        value = float(out.stdout.strip())
        return value if value > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def tools_installed() -> bool:
    """ffmpeg on the path and ffsubsync importable (the Docker image has both; a Mac may not)."""
    if not shutil.which("ffmpeg"):
        return False
    try:
        import importlib.util
        return importlib.util.find_spec("ffsubsync") is not None
    except (ImportError, ValueError):
        return False


class Tools:
    """The three outside steps, so tests can stand in for them."""

    def extract_audio(self, video: str, wav: str, max_seconds: Optional[int], read_rate: Optional[float],
                      timeout: float) -> None:
        """The sound of the first `max_seconds` (None = all) as 16 kHz mono, read at most `read_rate` times as
        fast as the film plays (None = as fast as the disk goes)."""
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
        if read_rate:
            cmd += ["-readrate", f"{read_rate:.2f}"]
        if max_seconds:
            cmd += ["-t", str(int(max_seconds))]
        cmd += ["-i", video, "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if done.returncode != 0 or not os.path.exists(wav):
            raise RuntimeError("ffmpeg: " + " ".join((done.stderr or "").split())[-300:])

    def sync(self, wav: str, subtitle: str, out: str, timeout: float) -> Tuple[int, str]:
        """ffsubsync against the sound file; (exit code, its log). Wide, colourless output keeps numbers on a line."""
        cmd = [sys.executable, "-c", _FFSUBSYNC, wav, "-i", subtitle, "-o", out,
               "--vad", "webrtc", "--skip-sync-on-low-quality"]
        env = {**os.environ, "COLUMNS": "400", "NO_COLOR": "1", "TERM": "dumb"}
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return done.returncode, (done.stdout or "") + "\n" + (done.stderr or "")

    def speech(self, wav: str) -> List[bool]:
        """Talking or not, per 10 ms of the sound file (webrtcvad, the detector ffsubsync uses)."""
        import wave

        import webrtcvad
        vad = webrtcvad.Vad(2)
        frames: List[bool] = []
        with wave.open(wav, "rb") as w:
            rate = w.getframerate()
            step = rate // 100
            while True:
                chunk = w.readframes(step)
                if len(chunk) < step * 2:
                    break
                try:
                    frames.append(vad.is_speech(chunk, rate))
                except Exception:
                    frames.append(False)
        return frames

    def lines(self, subtitle: str) -> List[Tuple[float, float]]:
        """(start, end) seconds of every line in a subtitle file."""
        import pysubs2
        subs = pysubs2.load(subtitle)
        return [(e.start / 1000.0, e.end / 1000.0) for e in subs if not e.is_comment and e.end > e.start]


def speech_match(lines: List[Tuple[float, float]], speech: List[bool]) -> Optional[float]:
    """The share (0-1) of the subtitle's line time, inside the listened stretch, that has talking under it.
    None when no line falls inside it."""
    span = len(speech)
    on = hit = 0
    for start, end in lines:
        a, b = max(0, int(start * 100)), min(span, int(end * 100))
        for i in range(a, b):
            on += 1
            hit += speech[i]
    return hit / on if on else None


class Busy(Exception):
    """Another fix is running."""


class SubtitleSync:
    """`db` is the DatabaseManager, `roots` the Movies and Shows folders, `data_dir` where backups go."""

    def __init__(self, db: Any, roots: Sequence[str], data_dir: str, config: Dict[str, Any],
                 tools: Optional[Tools] = None,
                 probe: Callable[[str], Optional[float]] = probe_duration,
                 available: Optional[Callable[[], bool]] = None,
                 clock: Callable[[], float] = time.time,
                 background: bool = True,
                 transcriber: Any = None,
                 heavy_lock: Optional[threading.Lock] = None) -> None:
        self.db = db
        self.roots = [os.path.abspath(r) for r in roots]
        self.dir = os.path.join(data_dir, "subtitle-sync")
        self.cfg = settings(config)
        self.tools = tools or Tools()
        self.probe = probe
        self._available = available or tools_installed
        self._available_cache: Optional[bool] = None
        self.clock = clock
        self.background = background
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        # Speech to text (services/nl_transcribe.py), when installed: lines are matched to the words heard.
        self.transcriber = transcriber
        # One heavy job on mars at a time, shared with automatic subtitles (services/nl_auto_subtitles.py).
        self.heavy = heavy_lock or threading.Lock()

    # --- which files ----------------------------------------------------------------------------------

    @property
    def available(self) -> bool:
        if not self.cfg["enabled"]:
            return False
        if self._available_cache is None:
            self._available_cache = bool(self._available())
        return self._available_cache

    def _files(self, source: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, str]]]:
        """(video's real path, {file name: real path} of its text subtitle files), or None."""
        if not source or not _inside(source["file_path"], self.roots):
            return None
        files = related_files(source["file_path"], self.roots)
        if not files:
            return None
        video = os.path.realpath(source["file_path"])
        subs = {os.path.basename(full): full for full, _ in files
                if full != video and full.lower().endswith(TEXT_SUBTITLE_EXTS) and not ai_kind(os.path.basename(full))}
        return video, subs

    def _locate(self, source_id: int, file_name: str) -> Optional[Tuple[Dict[str, Any], str, str]]:
        """(source row, video path, subtitle path) for one of that video's own subtitle files, else None."""
        if not file_name or os.path.basename(file_name) != file_name:
            return None
        source = self.db.get_source(source_id)
        found = self._files(source) if source else None
        if not found or file_name not in found[1]:
            return None
        return source, found[0], found[1][file_name]

    def _backup_path(self, source_id: int, file_name: str) -> str:
        return os.path.join(self.dir, "backups", str(int(source_id)), file_name)

    def _running_for(self, source_id: int, file_name: str) -> Optional[Dict[str, Any]]:
        for job in self.jobs.values():
            if job["state"] == "running" and job["source_id"] == source_id and job["file"] == file_name:
                return job
        return None

    # --- the player's track list ------------------------------------------------------------------------

    def annotate(self, source: Dict[str, Any], tracks: List[Dict[str, Any]]) -> None:
        """Marks the subtitle tracks that can be fixed (`fixable`), already were (`fixed`) or are being fixed
        (`fixing`: the job). A fixed file's URL gets its change time, so no player keeps the old one cached."""
        if not self.available or not source:
            return
        found = self._files(source)
        if not found:
            return
        subs = found[1]
        for t in tracks:
            name = t.get("file") or ""
            if not t.get("is_external") or t.get("picture") or name not in subs:
                continue
            t["fixable"] = True
            t["fixed"] = os.path.exists(self._backup_path(source["id"], name))
            job = self._running_for(source["id"], name)
            if job:
                t["fixing"] = self.public(job)
            if t.get("url"):
                try:
                    version = int(os.path.getmtime(subs[name]))
                except OSError:
                    continue
                t["url"] += ("&" if "?" in t["url"] else "?") + f"nlv={version}"

    # --- how long ---------------------------------------------------------------------------------------

    def options(self, source_id: int, file_name: str) -> Optional[Dict[str, Any]]:
        """The listening choices for one subtitle, each with its estimate. None = not a fixable file."""
        if not self.available:
            return None
        found = self._locate(source_id, file_name)
        if not found:
            return None
        source, video, _sub = found
        try:
            size = os.path.getsize(video)
        except OSError:
            return None
        duration = self.probe(video)
        is_show = source.get("season_number") is not None or source.get("episode_number") is not None
        whole = "Whole episode" if is_show else "Whole film"
        choices = []
        for m in self.cfg["choices_minutes"]:
            if m and duration and m * 60 >= duration:
                continue                                    # longer than the film: "whole" covers it
            secs = self._estimate(source_id, _sub, size, duration, m)
            choices.append({"minutes": m, "label": whole if m == 0 else f"First {m} minutes",
                            "seconds": round(secs), "time": time_label(secs)})
        running = next((j for j in self.jobs.values() if j["state"] == "running"), None)
        return {"file": file_name, "duration": duration, "choices": choices,
                "busy": self.public(running) if running else None}

    # --- doing it ---------------------------------------------------------------------------------------

    def public(self, job: Dict[str, Any]) -> Dict[str, Any]:
        left = None
        if job["state"] == "running":
            left = max(0, round(job["started"] + job["estimate"] - self.clock()))
        return {"id": job["id"], "state": job["state"], "source_id": job["source_id"], "file": job["file"],
                "minutes": job["minutes"], "estimate_seconds": round(job["estimate"]), "seconds_left": left,
                "time_left": time_label(left) if left is not None else None, "message": job.get("message"),
                "offset_seconds": job.get("offset_seconds"), "scale": job.get("scale"),
                "match_before": job.get("match_before"), "match_after": job.get("match_after")}

    def job(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.jobs.get(job_id)
        return self.public(job) if job else None

    def start(self, source_id: int, file_name: str, minutes: int) -> Optional[Dict[str, Any]]:
        """Starts a fix in the background; the job. None = not a fixable file. Raises Busy (another runs) or
        ValueError (a listening choice that isn't offered)."""
        if not self.available:
            return None
        found = self._locate(source_id, file_name)
        if not found:
            return None
        _source, video, sub = found
        if minutes not in self.cfg["choices_minutes"]:
            raise ValueError("Pick one of the offered listening times.")
        with self._lock:
            running = next((j for j in self.jobs.values() if j["state"] == "running"), None)
            if running:
                left = self.public(running)["time_left"]
                raise Busy(f"Mars is already fixing a subtitle ({left} left). Try again after that.")
            try:
                size = os.path.getsize(video)
            except OSError:
                return None
            estimate = self._estimate(source_id, sub, size, self.probe(video), minutes)
            job = {"id": uuid.uuid4().hex[:12], "state": "running", "source_id": source_id, "file": file_name,
                   "minutes": minutes, "estimate": estimate, "started": self.clock(), "video": video, "sub": sub,
                   "size": size}
            self.jobs[job["id"]] = job
            self._trim()
        if self.background:
            threading.Thread(target=self._run, args=(job,), daemon=True, name="subtitle-sync").start()
        else:
            self._run(job)
        return self.public(job)

    def _trim(self) -> None:
        done = [j for j in self.jobs.values() if j["state"] != "running"]
        for j in sorted(done, key=lambda j: j["started"])[:-20]:
            self.jobs.pop(j["id"], None)

    def _read_rate(self, video: str, size: int) -> Optional[float]:
        """How many times faster than the film plays ffmpeg may read it, so it stays under the cap."""
        cap = self.cfg.get("max_read_mb_per_second") or 0
        duration = self.probe(video)
        if not cap or not duration:
            return None
        film_rate = size / duration                        # bytes per second of film
        return max(1.0, cap * 1_000_000 / film_rate) if film_rate > 0 else None

    # --- the word way: lines matched to what was heard (services/nl_subtitle_words.py) -----------------

    def transcript_path(self, source_id: int) -> str:
        """Where the whole film's words are kept (written by automatic subtitles, or by a whole-film fix)."""
        return os.path.join(self.dir, "transcripts", f"{int(source_id)}.json")

    def _cached_transcript(self, source_id: int) -> Optional[Dict[str, Any]]:
        try:
            with open(self.transcript_path(source_id), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _words_way(self, source_id: int, sub: str) -> bool:
        """SRT files can be matched word by word when the words are known or can be heard."""
        if not sub.lower().endswith(".srt"):
            return False
        return os.path.exists(self.transcript_path(source_id)) or bool(self.transcriber and self.transcriber.available())

    def _estimate(self, source_id: int, sub: str, size: int, duration: Optional[float], minutes: int) -> float:
        if self._words_way(source_id, sub) and os.path.exists(self.transcript_path(source_id)):
            return self.cfg["start_seconds"] + 5                # the words are already known
        secs = estimate_seconds(size, duration, minutes, self.cfg)
        if self._words_way(source_id, sub):
            total = float(duration) if duration else 7200.0
            listen = total if minutes <= 0 else min(total, minutes * 60.0)
            secs += self.cfg["transcribe_seconds_per_minute"] * listen / 60.0
        return secs

    def _by_words(self, job: Dict[str, Any], wav: str, tmp_dir: str, timeout: float) -> Optional[Dict[str, Any]]:
        """Matches the subtitle to the words heard; the result, or None when this way can't decide."""
        transcript = self._cached_transcript(job["source_id"])
        if transcript is None:
            if not os.path.exists(wav):
                self.tools.extract_audio(job["video"], wav, job["minutes"] * 60 or None,
                                         self._read_rate(job["video"], job["size"]), timeout)
            transcript = self.transcriber.run(wav, os.path.join(tmp_dir, "words.json"), False, timeout)
            if not job["minutes"]:                          # the whole film: keep it for next time
                os.makedirs(os.path.dirname(self.transcript_path(job["source_id"])), exist_ok=True)
                with open(self.transcript_path(job["source_id"]), "w", encoding="utf-8") as f:
                    json.dump(transcript, f)
        spoken = lang3(transcript.get("language"))
        written = file_language(os.path.basename(job["sub"]))
        if transcript.get("translated") or (written and spoken and written != spoken):
            return None                                     # words in another language can't be matched
        from services.nl_auto_subtitles import subtitle_lines
        lines = subtitle_lines(job["sub"])
        result = align(lines, [tuple(w) for w in transcript.get("words") or []])
        result["lines_in"] = lines
        return result

    def _run(self, job: Dict[str, Any]) -> None:
        sub = job["sub"]
        tmp_dir = tempfile.mkdtemp(prefix="nl-subsync-")
        wav = os.path.join(tmp_dir, "sound.wav")
        out = os.path.join(tmp_dir, "fixed" + os.path.splitext(sub)[1].lower())
        timeout = max(300.0, job["estimate"] * 3 + 120)
        listen = job["minutes"] * 60 or None
        try:
            print(f"[NL] subtitle fix {job['id']}: {os.path.basename(sub)}, listening to "
                  f"{str(job['minutes']) + ' min' if job['minutes'] else 'all of it'}, estimate {round(job['estimate'])} s", flush=True)
            with self.heavy:
                job["started"] = self.clock()
                if self._words_way(job["source_id"], sub):
                    by_words = self._by_words(job, wav, tmp_dir, timeout)
                    if by_words is not None and by_words["share"] >= self.cfg["min_matched_share"]:
                        self._keep(job, to_srt(by_words["lines"]), out)
                        job["matched_share"] = by_words["share"]
                        self._finish(job, "done", words_message(by_words))
                        return
                    if by_words is not None:
                        print(f"[NL] subtitle fix {job['id']}: words matched {pct(by_words['share'])} of lines; "
                              "trying the voices", flush=True)
                if not os.path.exists(wav):
                    self.tools.extract_audio(job["video"], wav, listen, self._read_rate(job["video"], job["size"]), timeout)
                code, log = self.tools.sync(wav, sub, out, timeout)
            result = parse_result(log)
            if code != 0 or (result["changed"] and (not os.path.exists(out) or os.path.getsize(out) == 0)):
                tail = " ".join(log.split())[-300:]
                print(f"[NL] subtitle fix {job['id']} failed (exit {code}): {tail}", flush=True)
                self._finish(job, "failed", "Mars couldn't fix this subtitle's timing. Use + or − instead.")
                return
            if result["changed"]:
                speech = self.tools.speech(wav)
                before = speech_match(self.tools.lines(sub), speech)
                after = speech_match(self.tools.lines(out), speech)
                job["match_before"], job["match_after"] = before, after
                if before is not None and after is not None and after <= before:
                    result["changed"] = False              # the check says it got no better: keep the original
                    result["worse"] = True
            if result["changed"]:
                self._keep(job, None, out)
            job["offset_seconds"] = result["offset_seconds"]
            job["scale"] = result["scale"]
            message = result_message(result)
            if job.get("match_before") is not None and job.get("match_after") is not None:
                message += (f" Lines matched the voices {pct(job['match_before'])} before,"
                            f" {pct(job['match_after'])} {'after' if result['changed'] else 'with the fix'}.")
            self._finish(job, "done" if result["changed"] else "no_match", message)
        except subprocess.TimeoutExpired:
            self._finish(job, "failed", "Fixing took far longer than expected and was stopped. Nothing changed.")
        except Exception as e:                              # never leave a job "running" forever
            print(f"[NL] subtitle fix {job['id']} error: {type(e).__name__}: {e}", flush=True)
            self._finish(job, "failed", "Mars couldn't fix this subtitle's timing. Use + or − instead.")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def _keep(self, job: Dict[str, Any], text: Optional[str], out: str) -> None:
        """Backs up the very first original, then puts the fixed subtitle in its place."""
        sub = job["sub"]
        backup = self._backup_path(job["source_id"], job["file"])
        if not os.path.exists(backup):
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            shutil.copy2(sub, backup)
        if text is not None:
            with open(out, "w", encoding="utf-8") as f:
                f.write(text)
        shutil.copyfile(out, sub)

    def _finish(self, job: Dict[str, Any], state: str, message: str) -> None:
        job["message"] = message
        job["state"] = state
        print(f"[NL] subtitle fix {job['id']}: {state} after {round(self.clock() - job['started'])} s. {message}", flush=True)

    def undo(self, source_id: int, file_name: str) -> Optional[bool]:
        """Puts the original subtitle back. None = not a fixable file, False = nothing to undo."""
        found = self._locate(source_id, file_name)
        if not found:
            return None
        if self._running_for(source_id, file_name):
            raise Busy("This subtitle is being fixed right now. Undo after it finishes.")
        backup = self._backup_path(source_id, file_name)
        if not os.path.exists(backup):
            return False
        shutil.copyfile(backup, found[2])
        os.utime(found[2], None)                            # a new change time, so players fetch it again
        os.remove(backup)
        return True
