"""
Offline tests for automatic subtitles and word matching
(services/nl_auto_subtitles.py, services/nl_subtitle_words.py, the word way of services/nl_subtitle_sync.py)

    uv run python tests/test_nl_auto_subtitles.py

Real files in a throw-away folder. Whisper, ffmpeg, ffprobe and Jellyfin are stood in for: no model is
downloaded and nothing is heard for real.
"""

import json
import os
import random
import shutil
import sys
import tempfile
import threading
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import nl_fake  # noqa: E402
from services import nl_auto_subtitles as nas  # noqa: E402
from services import nl_subtitle_sync as nss  # noqa: E402
from services.jellyfin_playback import extract_tracks  # noqa: E402
from services.nl_people import pick_subtitle_track  # noqa: E402
from services.nl_subtitle_words import align, file_language, lines_from_segments, to_srt, words_of, wrap  # noqa: E402

failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ✅ {label}")
    else:
        print(f"  ❌ {label} {detail}")
        failures.append(label)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb" if isinstance(data, bytes) else "w") as f:
        f.write(data)


# A made-up script: 120 lines. The subtitle's copy has an extra scene (lines 40-49) this copy doesn't, and
# everything is 1.2 s early on top.
random.seed(3)
VOCAB = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa "
         "quebec romeo sierra tango uniform victor whiskey xray yankee zulu the a you i").split()
LINES, t = [], 5.0
for i in range(120):
    n = random.randint(3, 8)
    text = " ".join(random.choice(VOCAB) for _ in range(n))
    LINES.append((round(t, 3), round(t + n * 0.35, 3), text))
    t += n * 0.35 + random.uniform(0.5, 3)
GAP = LINES[50][0] - LINES[40][0]
HEARD, TRUTH = [], {}
for i, (s, e, text) in enumerate(LINES):
    if 40 <= i < 50:
        continue
    off = 1.2 - (GAP if i >= 50 else 0)
    ws = text.split()
    for p, w in enumerate(ws):
        if random.random() < 0.15:
            continue                                         # a word the model missed
        at = s + off + (e - s) * p / len(ws)
        HEARD.append((round(at, 3), round(at + 0.3, 3), " " + w.capitalize() + ","))
    TRUTH[text] = s + off

print("word matching")
r = align(LINES, HEARD)
got = {text: s for s, _e, text in r["lines"]}
errors = [abs(got[k] - v) for k, v in TRUTH.items() if k in got]
check("lines from the extra scene are dropped", all(LINES[i][2] not in got for i in range(40, 50)), r["dropped"])
check("every other line kept, within 0.25 s", len(errors) == 110 and max(errors) < 0.25, (len(errors), max(errors or [0])))
check("shares and shifts reported", r["share"] > 0.85 and r["shifts"][0] == 1.2 and r["shifts"][1] < -30, r["shifts"])
check("nothing heard: nothing kept", align(LINES, [])["lines"] == [] and align(LINES, [])["share"] == 0.0)
check("plain words: tags, cues, speakers and punctuation go",
      words_of("<i>JOHN: Don’t</i> [laughs] go-on (sighs) ♪ la la ♪ Hey!") == ["don't", "go", "on", "hey"])
check("file language from the name", file_language("Film.en.srt") == "eng" and file_language("Film.sdh.eng.srt") == "eng"
      and file_language("Film.srt") == "" and file_language("Film (2020).fre.srt") == "fra")
check("long lines wrap to two rows", wrap("This is a fairly long subtitle line that needs two rows to read").count("\n") == 1)
check("SRT text", to_srt([(1.5, 3.25, "Hi")]) == "1\n00:00:01,500 --> 00:00:03,250\nHi\n")
segs = [(0.0, 9.0, "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen")]
words = [(i * 0.5, i * 0.5 + 0.4, " " + w) for i, w in enumerate(segs[0][2].split())]
made = lines_from_segments(segs, words, max_chars=40, max_seconds=6.0)
check("AI subtitle lines: a long sentence is split on word times", len(made) >= 2 and made[0][0] == 0.0 and all(len(x[2]) <= 40 for x in made), made)

print("tracks and picking")
tr = extract_tracks({"MediaStreams": [
    {"Index": 3, "Type": "Subtitle", "Codec": "subrip", "Language": "eng", "IsExternal": True, "Path": "/m/F/F.eng.ai-timed.srt"},
    {"Index": 4, "Type": "Subtitle", "Codec": "subrip", "Language": "eng", "IsExternal": True, "Path": "/m/F/F.eng.ai-subtitles.srt"},
    {"Index": 5, "Type": "Subtitle", "Codec": "subrip", "Language": "eng", "IsExternal": True, "Path": "/m/F/F.eng.srt"},
]}, "jf1", "ms1")["subtitle_tracks"]
labels = {t["index"]: t["label"] for t in tr}
check("labels say AI-timed and AI subtitles", labels[3].endswith("· AI-timed") and labels[4].endswith("· AI subtitles")
      and "AI" not in labels[5], labels)
check("AI-timed first, then AI subtitles, then another downloaded file", pick_subtitle_track(tr, "eng")["index"] == 3
      and pick_subtitle_track(tr[1:], "eng")["index"] == 4)

print("automatic subtitles")
tmp = tempfile.mkdtemp()
ctx = nl_fake.boot(tmp)
state, db = ctx["state"], ctx["db"]
movies = state.jellyfin_service.movie_dir
shows = state.jellyfin_service.tv_dir


class FakeTools:
    def __init__(self):
        self.reads = []
        self.syncs = []

    def extract_audio(self, video, wav, max_seconds, read_rate, timeout):
        self.reads.append((video, max_seconds, read_rate))
        write(wav, b"RIFF")

    def sync(self, reference, subtitle, out, timeout):
        self.syncs.append((reference, subtitle))
        shutil.copyfile(subtitle, out)
        return 0, "offset seconds: -1.000"


class FakeTranscriber:
    def __init__(self):
        self.calls = []
        self.language = "en"

    def available(self):
        return True

    def run(self, wav, out_json, translate, timeout):
        self.calls.append(translate)
        segments = [[s + 1.2, e + 1.2, text] for s, e, text in LINES[:40]]
        return {"language": "en" if translate else self.language, "duration": 1500.0, "translated": translate,
                "segments": segments, "words": [list(w) for w in HEARD]}


class FakeJellyfin:
    def __init__(self):
        self.searches, self.refreshed, self.results = [], [], [{"id": "os-1"}]
        self.content = to_srt(LINES)

    def search(self, source, language):
        self.searches.append(language)
        return self.results

    def download(self, source, subtitle_id):
        stem = os.path.splitext(source["file_path"])[0]
        write(stem + ".en.srt", self.content)

    def refresh(self, source):
        self.refreshed.append(source["id"])


probes = {}


def probe(path):
    return probes.get(os.path.basename(path), {"duration": 1500.0, "audio": ["eng"], "subtitles": []})


def make(folder, name, title, **kw):
    path = os.path.join(folder, name)
    write(path, b"v" * 50_000)
    db.register_source_file(path, title, 2020, kw.pop("kind", "movie"), **kw)
    with db.get_connection() as conn:
        return path, conn.execute("SELECT id FROM media_sources WHERE file_path = ?", (path,)).fetchone()["id"]


night = [False]


def run_one(sid):
    """Runs the queued job of one item (queueing it first if needed)."""
    if not any(j["source_id"] == sid for j in auto.queue):
        auto.enqueue(sid, 1)
    job = next(j for j in auto.queue if j["source_id"] == sid)
    auto.queue.remove(job)
    auto.current = job
    auto.run(job)

tools, trans, jf = FakeTools(), FakeTranscriber(), FakeJellyfin()
auto = nas.AutoSubtitles(db, [movies, shows], tmp, {"auto_subtitles": {"enabled": True}}, jf, trans, threading.Lock(),
                         nss.settings({}), tools=tools, probe=probe, sleep=lambda s: None,
                         now=lambda: datetime(2026, 12, 12, 3 if night[0] else 18, 0))

plain, plain_id = make(os.path.join(movies, "Plain (2020)"), "Plain.mkv", "Plain")
inside, inside_id = make(os.path.join(movies, "Inside (2020)"), "Inside.mkv", "Inside")
probes["Inside.mkv"] = {"duration": 1500.0, "audio": ["eng"], "subtitles": [{"codec": "subrip", "language": ""}]}
nextto, nextto_id = make(os.path.join(movies, "Nextto (2020)"), "Nextto.mkv", "Nextto")
write(os.path.join(movies, "Nextto (2020)", "Nextto.en.srt"), "1\n00:00:01,000 --> 00:00:02,000\nHi\n")
foreign, foreign_id = make(os.path.join(movies, "Amelie (2001)"), "Amelie.mkv", "Amelie")
probes["Amelie.mkv"] = {"duration": 1500.0, "audio": ["fre"], "subtitles": [{"codec": "subrip", "language": "fre"}]}

check("no subtitle at all: needed", auto.need(db.get_source(plain_id))[0] is True)
check("an unlabelled one inside, English sound: not needed", auto.need(db.get_source(inside_id))[0] is False)
check("an English file next to it: not needed", auto.need(db.get_source(nextto_id))[0] is False)
check("only French inside a French film: needed", auto.need(db.get_source(foreign_id))[0] is True)

old_path, old_id = make(os.path.join(movies, "Old (1999)"), "Old.mkv", "Old")
with db.get_connection() as conn:
    conn.execute("UPDATE media_sources SET created_at = '2020-01-01 10:00:00' WHERE id = ?", (old_id,))
    conn.execute("UPDATE media_sources SET created_at = '2020-01-01 10:00:00' WHERE id NOT IN (?, ?, ?, ?)",
                 (plain_id, inside_id, nextto_id, foreign_id))
added = auto.scan()
queued = [j["source_id"] for j in auto.queue]
check("new items are queued; an older one waits for the night", plain_id in queued and old_id not in queued and added["older"] == 0, queued)
night[0] = True
auto.cfg["backlog_per_night"] = 1
auto.scan()
check("at night, older ones too, as many as allowed", [j["source_id"] for j in auto.queue if j["priority"] == 2] == [old_id])
auto.scan()
check("...and not twice", sum(1 for j in auto.queue if j["source_id"] == old_id) == 1)
night[0] = False

rows = [
    {"id": 1, "title": "amelie", "season_number": None, "episode_number": None},
    {"id": 2, "title": "scrubs", "season_number": 1, "episode_number": 2},
    {"id": 3, "title": "new girl", "season_number": 1, "episode_number": 2},
    {"id": 4, "title": "scrubs", "season_number": 1, "episode_number": 1},
    {"id": 5, "title": "new girl", "season_number": 1, "episode_number": 1},
    {"id": 6, "title": "heat", "season_number": None, "episode_number": None},
]
auto.cfg["first"] = nas.settings({"auto_subtitles": {"first": ["New Girl", "Scrubs"]}})["first"]
check("older ones: named titles first, in order, episodes in order; the rest newest first",
      [r["id"] for r in auto._backlog_order(rows)] == [5, 3, 4, 2, 1, 6])
auto.cfg["first"] = []

st = auto.status(plain_id)
check("status while waiting: time left", st and st["state"] == "waiting" and st["time_left"], st)
check("an older item has no popup in the day", auto.status(old_id) is None)

job = auto._next()
check("new items go first", job["source_id"] in (plain_id, inside_id, nextto_id, foreign_id) and job["priority"] == 1)
while job and job["priority"] == 1:
    if job["source_id"] == foreign_id:                     # done on its own further down
        auto.queue.append(job)
        auto.current = None
        job = next((j for j in auto.queue if j["priority"] == 1 and j["source_id"] != foreign_id), None)
        if job is None:
            break
        auto.queue.remove(job)
        auto.current = job
    auto.run(job)
    job = next((j for j in auto.queue if j["priority"] == 1 and j["source_id"] != foreign_id), None)
    if job:
        auto.queue.remove(job)
        auto.current = job
stem = os.path.splitext(plain)[0]
ai_file, timed_file = stem + ".eng.ai-subtitles.srt", stem + ".eng.ai-timed.srt"
check("AI subtitles written next to the video", os.path.exists(ai_file))
check("the downloaded subtitle was matched and saved as AI-timed", os.path.exists(timed_file))
timed = nas.subtitle_lines(timed_file)
check("AI-timed lines sit where they were heard, extra scene gone",
      len(timed) == 110 and max(abs(s - TRUTH[text]) for s, _e, text in timed) < 0.25)
check("the download was searched in English and Jellyfin asked to look again", jf.searches == ["eng"] and plain_id in jf.refreshed)
check("the whole film was read at most 20 MB/s", tools.reads[-1][1] is None and tools.reads[-1][2] >= 1.0, tools.reads[-1])
st = auto.status(plain_id)
check("status done, with both files", st["state"] == "done" and len(st["files"]) == 2 and "matched" in st["message"], st)
check("a note keeps it from running again", auto.done_before(plain_id) and not auto.enqueue(plain_id, 1))
check("the words are kept for Fix timing", os.path.exists(auto.transcript_path(plain_id)))
check("items that already had subtitles are noted as not needed",
      json.load(open(auto._marker(inside_id)))["state"] == "not_needed")

print("a poor match keeps only the AI subtitles")
poor, poor_id = make(os.path.join(movies, "Poor (2020)"), "Poor.mkv", "Poor")
jf.content = to_srt([(i * 3.0, i * 3.0 + 2, "nothing like it at all zz%d qq%d" % (i, i)) for i in range(50)])
run_one(poor_id)
pstem = os.path.splitext(poor)[0]
check("AI subtitles yes, AI-timed no", os.path.exists(pstem + ".eng.ai-subtitles.srt") and not os.path.exists(pstem + ".eng.ai-timed.srt"))
check("and says why", "didn't match this copy well enough" in auto.status(poor_id)["message"], auto.status(poor_id))
jf.content = to_srt(LINES)

print("a French film: translated, then matched by timing")
trans.calls.clear()
run_one(foreign_id)
check("translated into English", trans.calls == [True], trans.calls)
check("downloaded English subtitle timed against the AI one (not word by word)", tools.syncs and tools.syncs[-1][0].endswith(".eng.ai-subtitles.srt"))

print("nothing heard")
quiet, quiet_id = make(os.path.join(movies, "Quiet (2020)"), "Quiet.mkv", "Quiet")
trans_quiet = FakeTranscriber()
trans_quiet.run = lambda wav, out, translate, timeout: {"language": "en", "segments": [], "words": [], "translated": False}
auto.transcriber = trans_quiet
run_one(quiet_id)
check("no talking: says so, writes nothing", auto.status(quiet_id)["state"] == "failed"
      and not os.path.exists(os.path.splitext(quiet)[0] + ".eng.ai-subtitles.srt"))
auto.transcriber = trans

print("settings and switch")
check("off unless turned on", nas.settings({})["enabled"] is False and nas.settings({})["language"] == "eng")
check("runs only in prod under Homelab", nas.runs_here({"enabled": True, "run_in": ["prod"]}, "prod")
      and not nas.runs_here({"enabled": True, "run_in": ["prod"]}, "dev") and nas.runs_here({"enabled": True, "run_in": ["prod"]}, ""))

print("Fix timing, the word way")
fix_dir = os.path.join(movies, "Fixme (2020)")
fix_video, fix_id = make(fix_dir, "Fixme.mkv", "Fixme")
fix_sub = os.path.join(fix_dir, "Fixme.en.srt")
write(fix_sub, to_srt(LINES))
sync = nss.SubtitleSync(db, [movies, shows], tmp, {}, tools=FakeTools(), probe=lambda p: 1500.0,
                        available=lambda: True, background=False, transcriber=trans)
write(sync.transcript_path(fix_id), json.dumps(trans.run("", "", False, 0)))
opts = sync.options(fix_id, "Fixme.en.srt")
check("with the words known it takes seconds", all(c["time"] == "under a minute" for c in opts["choices"]), opts["choices"])
job = sync.start(fix_id, "Fixme.en.srt", 10)
fixed = nas.subtitle_lines(fix_sub)
check("fixed word by word: extra scene gone, times right", job["state"] == "done" and len(fixed) == 110
      and max(abs(s - TRUTH[text]) for s, _e, text in fixed) < 0.25, job["message"])
check("the message says how much matched and what went", "matched the words heard" in job["message"]
      and "10 lines from scenes this copy doesn't have" in job["message"], job["message"])
check("the original can still be brought back", sync.undo(fix_id, "Fixme.en.srt") is True)
check("our own files can't be fixed", sync._locate(plain_id, "Plain.eng.ai-timed.srt") is None)

print("the player page")
js = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "nl", "player.js"), encoding="utf-8").read()
check("it follows subtitles being made and switches them on", "function watchAutoSubtitles" in js and "/api/nl/auto-subtitles/" in js
      and "function autoSubtitlesReady" in js and 't.ai === "timed"' in js)
check("it says how long", "Mars is making subtitles for this" in js)

shutil.rmtree(tmp, ignore_errors=True)
if failures:
    print(f"\n{len(failures)} FAILED")
    sys.exit(1)
print("\nall automatic subtitle tests passed")
