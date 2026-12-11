"""
Offline tests for "Fix timing" (services/nl_subtitle_sync.py and /api/nl/subtitle-fix/...)

    uv run python tests/test_nl_subtitle_sync.py

Real files in a throw-away folder; Jellyfin is faked (tests/nl_fake.py) and so are ffmpeg/ffsubsync, except in
the last part, which runs the real tools on a made-up two-minute film when ffmpeg is installed.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import nl_fake  # noqa: E402
from services import nl_subtitle_sync as nss  # noqa: E402
from services.jellyfin_playback import extract_tracks  # noqa: E402

failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ✅ {label}")
    else:
        print(f"  ❌ {label} {detail}")
        failures.append(label)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


SRT = b"1\n00:00:10,000 --> 00:00:12,000\nHello\n\n2\n00:00:20,000 --> 00:00:22,000\nAgain\n"
FIXED = b"1\n00:00:07,000 --> 00:00:09,000\nHello\n\n2\n00:00:17,000 --> 00:00:19,000\nAgain\n"


class FakeTools:
    """Stands in for ffmpeg and ffsubsync."""

    def __init__(self):
        self.calls = []
        self.log = "INFO score: 120.0\nINFO offset seconds: -3.000\nINFO framerate scale factor: 1.000\n"
        self.code = 0
        self.match = (0.4, 0.8)      # before, after
        self.fail_extract = False

    def extract_audio(self, video, wav, max_seconds, read_rate, timeout):
        self.calls.append(("extract", video, max_seconds, read_rate))
        if self.fail_extract:
            raise RuntimeError("ffmpeg: no audio")
        write(wav, b"RIFF")

    def sync(self, wav, subtitle, out, timeout):
        self.calls.append(("sync", subtitle))
        if "leaving subtitles unmodified" not in self.log and self.code == 0:
            write(out, FIXED)
        return self.code, self.log

    def speech(self, wav):
        return [True] * 10

    def lines(self, subtitle):
        with open(subtitle, "rb") as f:
            return f.read()

    # speech_match is called with whatever lines() gave: answer before/after from self.match


print("pure parts")
cfg = nss.settings({})
check("defaults: 10, 20 minutes and whole; 35 MB/s disk, 20 MB/s cap",
      cfg["choices_minutes"] == [10, 20, 0] and cfg["read_mb_per_second"] == 35 and cfg["max_read_mb_per_second"] == 20, cfg)
check("bad settings fall back", nss.settings({"subtitle_sync": {"choices_minutes": "x", "read_mb_per_second": -1}})["choices_minutes"] == [10, 20, 0])
remux = 80 * 10**9
two_hours = 7200.0
est20 = nss.estimate_seconds(remux, two_hours, 20, cfg)
est_all = nss.estimate_seconds(remux, two_hours, 0, cfg)
# 20 of 120 minutes = 13.3 GB at the 20 MB/s cap = 667 s, + 60 s listening + 10 s start
check("80 GB remux, 20 minutes: about 12 min (capped at 20 MB/s)", 700 < est20 < 760 and nss.time_label(est20) == "about 12 min", est20)
check("80 GB remux, whole film: over an hour", est_all > 3600 and nss.time_label(est_all).startswith("about 1 h"), nss.time_label(est_all))
episode = nss.estimate_seconds(400 * 10**6, 1320.0, 10, cfg)
check("400 MB episode, 10 minutes: under a minute", nss.time_label(episode) == "under a minute", episode)
check("no cap: the disk speed", nss.estimate_seconds(35 * 10**6, 100.0, 0, {**cfg, "max_read_mb_per_second": 0, "work_seconds_per_minute": 0, "start_seconds": 0}) == 1.0)
check("time labels", nss.time_label(10) == "under a minute" and nss.time_label(90) == "about 2 min" and nss.time_label(3600) == "about 1 h")
wrapped = "INFO     offset seconds: -2.930      ffsubsync.py:256\n  INFO framerate scale\n factor: 1.043"
r = nss.parse_result(wrapped)
check("ffsubsync's log is read, even wrapped", r == {"changed": True, "offset_seconds": -2.93, "scale": 1.043}, r)
check("low quality = unchanged", nss.parse_result("WARNING low-quality alignment; leaving subtitles\n unmodified")["changed"] is False)
check("message: earlier, speed", nss.result_message({"changed": True, "offset_seconds": -2.93, "scale": 1.043})
      == "Subtitle timing fixed: moved 2.9 s earlier and matched to this version's speed.")
check("message: later", "moved 1.5 s later" in nss.result_message({"changed": True, "offset_seconds": 1.5, "scale": 1.0}))
check("message: no match", "wasn't changed" in nss.result_message({"changed": False}))
check("speech match: share of line time with talking",
      nss.speech_match([(0.0, 0.1), (0.2, 0.3)], [True] * 10 + [False] * 10 + [False] * 10) == 0.5)
check("speech match: nothing inside the listened part = None", nss.speech_match([(100.0, 101.0)], [True] * 10) is None)

print("server")
tmp = tempfile.mkdtemp()
ctx = nl_fake.boot(tmp)
client, state, db, fake = ctx["client"], ctx["state"], ctx["db"], ctx["fake"]
movies = state.jellyfin_service.movie_dir
film = os.path.join(movies, "Delta (2022)", "Delta.2022.mkv")
sub = os.path.join(movies, "Delta (2022)", "Delta.2022.en.srt")
write(film, b"v" * 100_000)
write(sub, SRT)
write(os.path.join(movies, "Delta (2022)", "Delta.2022.en.sup"), b"pgs")
db.register_source_file(film, "Delta", 2022, "movie")
outside = os.path.join(tmp, "elsewhere", "Kappa.mkv")
write(outside, b"k")
write(os.path.join(tmp, "elsewhere", "Kappa.en.srt"), SRT)
db.register_source_file(outside, "Kappa", 2010, "movie")
with db.get_connection() as conn:
    ids = {r["title"]: r["id"] for r in conn.execute("SELECT id, title FROM media_items")}
    sources = {r["file_path"]: r["id"] for r in conn.execute("SELECT id, file_path FROM media_sources")}
sid = sources[film]

tools = FakeTools()
_real_match = nss.speech_match
nss_match_calls = []


def fake_match(lines, speech):
    nss_match_calls.append(lines)
    return tools.match[0] if lines == SRT else tools.match[1]


nss.speech_match = fake_match
state.subtitle_sync = nss.SubtitleSync(db, [movies, state.jellyfin_service.tv_dir], tmp, {}, tools=tools,
                                       probe=lambda p: 6000.0, available=lambda: True, background=False)

r = client.get(f"/api/nl/subtitle-fix/{sid}", params={"file": "Delta.2022.en.srt"})
o = r.json()
check("options: three choices with times", r.status_code == 200 and [c["minutes"] for c in o["choices"]] == [10, 20, 0]
      and o["choices"][2]["label"] == "Whole film" and o["choices"][0]["time"] == "under a minute", o)
check("options: a picture subtitle can't be fixed", client.get(f"/api/nl/subtitle-fix/{sid}", params={"file": "Delta.2022.en.sup"}).status_code == 404)
check("options: a name with a folder is refused", client.get(f"/api/nl/subtitle-fix/{sid}", params={"file": "../Delta (2022)/Delta.2022.en.srt"}).status_code == 404)
check("options: outside Movies and Shows is refused", client.get(f"/api/nl/subtitle-fix/{sources[outside]}", params={"file": "Kappa.en.srt"}).status_code == 404)
short = nss.SubtitleSync(db, [movies], tmp, {}, tools=tools, probe=lambda p: 900.0, available=lambda: True, background=False)
check("a 15-minute episode: 20 minutes isn't offered (whole covers it)", [c["minutes"] for c in short.options(sid, "Delta.2022.en.srt")["choices"]] == [10, 0])

r = client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 7})
check("only offered listening times", r.status_code == 400, r.text)
r = client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 20})
job = r.json()
check("fix runs and reports", r.status_code == 200 and job["state"] == "done" and "moved 3.0 s earlier" in job["message"]
      and "40% before, 80% after" in job["message"], job)
check("listened 20 minutes, read at most 20 MB/s (100 kB file over 6000 s plays slower than that)",
      tools.calls[0][2] == 1200 and tools.calls[0][3] and tools.calls[0][3] >= 1.0, tools.calls)
with open(sub, "rb") as f:
    check("subtitle file now has the fixed timing", f.read() == FIXED)
backup = os.path.join(tmp, "subtitle-sync", "backups", str(sid), "Delta.2022.en.srt")
with open(backup, "rb") as f:
    check("original kept as a backup", f.read() == SRT)
check("job can be read back", client.get(f"/api/nl/subtitle-fix/job/{job['id']}").json()["state"] == "done")
check("unknown job: 404", client.get("/api/nl/subtitle-fix/job/nope").status_code == 404)

tools.match = (0.6, 0.5)
write(sub, SRT)
os.remove(backup)
job = client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 10}).json()
with open(sub, "rb") as f:
    check("a fix that matches worse is not kept", job["state"] == "no_match" and f.read() == SRT and not os.path.exists(backup), job)
check("and says so", "didn't match the voices better" in job["message"], job["message"])
tools.match = (0.4, 0.8)

tools.log = "WARNING low-quality alignment; leaving subtitles unmodified"
job = client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 10}).json()
check("no clear match: nothing changed", job["state"] == "no_match" and "wasn't changed" in job["message"], job)
tools.log, tools.code = "boom", 1
job = client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 10}).json()
check("ffsubsync failing: failed, file untouched", job["state"] == "failed" and open(sub, "rb").read() == SRT, job)
tools.code, tools.fail_extract = 0, True
job = client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 10}).json()
check("ffmpeg failing: failed, never left running", job["state"] == "failed", job)
tools.fail_extract = False
tools.log = "INFO offset seconds: -3.000\nINFO framerate scale factor: 1.000\n"

print("one at a time, undo")
state.subtitle_sync.jobs["x"] = {"id": "x", "state": "running", "source_id": 999, "file": "a.srt", "minutes": 10,
                                 "estimate": 600.0, "started": time.time(), "video": "", "sub": ""}
r = client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 10})
check("a second fix waits: 409 with time left", r.status_code == 409 and "about 10 min left" in r.json()["detail"], r.text)
check("options say mars is busy", client.get(f"/api/nl/subtitle-fix/{sid}", params={"file": "Delta.2022.en.srt"}).json()["busy"]["id"] == "x")
del state.subtitle_sync.jobs["x"]
client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 10})
client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 20})
with open(backup, "rb") as f:
    check("a second fix keeps the very first original", f.read() == SRT)
r = client.post(f"/api/nl/subtitle-fix/{sid}/undo", json={"file": "Delta.2022.en.srt"})
with open(sub, "rb") as f:
    check("undo puts the original back and drops the backup", r.status_code == 200 and f.read() == SRT and not os.path.exists(backup), r.text)
r = client.post(f"/api/nl/subtitle-fix/{sid}/undo", json={"file": "Delta.2022.en.srt"})
check("nothing to undo: 409", r.status_code == 409 and r.json()["code"] == "nothing_to_undo", r.text)

print("the player's track list")
fake.items[film] = "jfD"
state.jellyfin_playback._last_refresh = None
_request = fake.request


def request(method, url, **kw):
    resp = _request(method, url, **kw)
    if url.endswith("/Items/jfD/PlaybackInfo"):
        resp._json["MediaSources"][0]["MediaStreams"] = [
            {"Index": 0, "Type": "Video", "Codec": "h264"},
            {"Index": 1, "Type": "Audio", "Codec": "aac", "Language": "eng", "Channels": 2},
            {"Index": 2, "Type": "Subtitle", "Codec": "subrip", "Language": "eng", "IsExternal": True,
             "IsTextSubtitleStream": True, "Path": "/media/Movies/Delta (2022)/Delta.2022.en.srt",
             "DeliveryMethod": "External", "DeliveryUrl": "/Videos/jfD/ms-jfD/Subtitles/2/0/Stream.srt?api_key=" + nl_fake.SECRET},
            {"Index": 3, "Type": "Subtitle", "Codec": "subrip", "Language": "fre", "IsExternal": False,
             "IsTextSubtitleStream": True, "DeliveryMethod": "External"},
        ]
    return resp


fake.request = request
client.post(f"/api/nl/subtitle-fix/{sid}", json={"file": "Delta.2022.en.srt", "minutes": 10})
r = client.get(f"/api/nl/play/{ids['Delta']}")
tracks = {t["index"]: t for t in r.json().get("subtitle_tracks", [])}
ext = tracks.get(2, {})
check("downloaded subtitle: fixable, fixed, its own file name", ext.get("fixable") and ext.get("fixed") and ext.get("file") == "Delta.2022.en.srt", ext)
check("its URL carries the file's version (no stale copy after a fix)", "nlv=" in (ext.get("url") or "") and nl_fake.SECRET not in ext.get("url", ""), ext.get("url"))
check("a subtitle inside the film is not fixable", not tracks.get(3, {}).get("fixable") and "file" not in tracks.get(3, {}), tracks.get(3))
state.subtitle_sync._available_cache = None
state.subtitle_sync._available = lambda: False
r = client.get(f"/api/nl/play/{ids['Delta']}")
check("without ffmpeg nothing is fixable", not any(t.get("fixable") for t in r.json().get("subtitle_tracks", [])))
fake.request = _request

print("extract_tracks keeps only the file name")
t = extract_tracks({"MediaStreams": [{"Index": 5, "Type": "Subtitle", "Codec": "subrip", "IsExternal": True,
                                       "Path": "C:\\media\\Film\\Film.en.srt"}]}, "jf1", "ms1")["subtitle_tracks"][0]
check("Windows-style path -> name", t.get("file") == "Film.en.srt", t)

print("the player page")
js = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "nl", "player.js"), encoding="utf-8").read()
check("Subtitle settings offer Fix timing and Undo", "fixTimingItems().forEach" in js and '"Fix timing…"' in js and '"Undo timing fix"' in js)
check("it asks the times, starts, follows and swaps the file in",
      "/api/nl/subtitle-fix/" in js and "function followFix" in js and "function reloadSubtitleFile" in js)
check("after a fix the delay goes back to 0", "S.subDelay = 0;\n      player.setSubtitleDelay(0);" in js)

print("real ffmpeg + ffsubsync (a made-up film with a subtitle 3 s late)")
nss.speech_match = _real_match
if not nss.tools_installed():
    print("  (skipped: ffmpeg or ffsubsync isn't installed here)")
else:
    import math
    import random
    import wave
    from array import array
    work = tempfile.mkdtemp()
    random.seed(1)
    t, segs = 3.0, []
    while t < 110:
        d = random.uniform(1.0, 3.0)
        segs.append((t, t + d))
        t += d + random.uniform(1, 4)
    rate = 16000
    buf = array("h", [0]) * int(120 * rate)
    for a, b in segs:
        for n in range(int(a * rate), int(b * rate)):
            x = n / rate
            buf[n] = int((math.sin(2 * math.pi * 180 * x) + 0.6 * math.sin(2 * math.pi * 420 * x)) * (0.6 + 0.4 * math.sin(8 * math.pi * x)) * 6000)
    with wave.open(os.path.join(work, "a.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(buf.tobytes())

    def stamp(s):
        return f"00:{int(s // 60):02d}:{int(s % 60):02d},{int(round((s % 1) * 1000)) % 1000:03d}"

    real_dir = os.path.join(movies, "Echo (2023)")
    real_film = os.path.join(real_dir, "Echo.mkv")
    os.makedirs(real_dir, exist_ok=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", os.path.join(work, "a.wav"), "-c:a", "aac", real_film], check=True)
    with open(os.path.join(real_dir, "Echo.en.srt"), "w") as f:
        for i, (a, b) in enumerate(segs):
            f.write(f"{i + 1}\n{stamp(a + 3)} --> {stamp(b + 3)}\nLine {i}\n\n")
    db.register_source_file(real_film, "Echo", 2023, "movie")
    with db.get_connection() as conn:
        echo = conn.execute("SELECT id FROM media_sources WHERE file_path = ?", (real_film,)).fetchone()["id"]
    real = nss.SubtitleSync(db, [movies], work, {}, background=False)
    started = time.time()
    job = real.start(echo, "Echo.en.srt", 0)
    check("real tools find the 3 s and keep a better match", job["state"] == "done" and abs(job["offset_seconds"] + 3) < 0.2
          and job["match_after"] > job["match_before"], job)
    print(f"  ({round(time.time() - started, 1)} s; {job['message']})")
    shutil.rmtree(work, ignore_errors=True)

shutil.rmtree(tmp, ignore_errors=True)
if failures:
    print(f"\n{len(failures)} FAILED")
    sys.exit(1)
print("\nall subtitle fix tests passed")
