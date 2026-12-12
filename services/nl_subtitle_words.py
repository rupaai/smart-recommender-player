"""
Subtitle lines matched to the words heard (services/nl_subtitle_words.py). No files, no models: pure logic.

Labiba's idea (2026-12-12): let a speech-to-text model (Whisper, on mars) write down what is said, with a time
on every word, then match each line of a downloaded subtitle to those words. Each line gets its own time, so a
subtitle made for another cut of the film works too (New Girl's pilot: one .srt was up to 2 min 22 s late, in
jumps, because its copy had extra scenes). Lines from scenes this copy doesn't have are dropped.

How `align()` works, in plain steps:
1. Both sides become lists of plain words (lower case, no punctuation, no [sound cues] or speaker names).
2. The two lists are lined up with Python's difflib (the longest runs of the same words in the same order).
   Only runs of at least `min_run` words count, so a lone "the" or "okay" never decides anything.
3. A line with matched words is an anchor. Its shift is the median of (time the word was heard - where the
   word sits in the line's old time). An anchor whose shift disagrees with both neighbours by over 2 s is a
   false match and is dropped.
4. A line between two anchors with about the same shift gets the shift in between. Between anchors whose
   shifts differ (a cut), it takes whichever shift puts it in the gap between them; if neither fits, it is from
   a scene this copy doesn't have and is dropped. Lines before the first or after the last anchor take its shift.
5. Lines are put in order and trimmed so they never overlap.
"""

from __future__ import annotations

import difflib
import re
from statistics import median
from typing import Any, Dict, List, Optional, Sequence, Tuple

Line = Tuple[float, float, str]          # start, end (seconds), text
Word = Tuple[float, float, str]          # start, end (seconds), word as heard

_TAGS = re.compile(r"<[^>]*>|\{[^}]*\}")
_CUES = re.compile(r"\[[^\]]*\]|\([^)]*\)|♪[^♪]*♪")
_SPEAKER = re.compile(r"^\s*-?\s*[A-Z][A-Z .'-]{1,24}:\s*", re.M)
_TOKEN = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)*")

# Our own subtitle files next to a video: "<video>.eng.ai-subtitles.srt" (written from what was heard) and
# "<video>.eng.ai-timed.srt" (a downloaded subtitle matched to this copy).
AI_SUBTITLES = "ai-subtitles"
AI_TIMED = "ai-timed"


def ai_kind(name: str) -> Optional[str]:
    """"timed" / "generated" for our own files, else None."""
    low = (name or "").lower()
    if f".{AI_TIMED}." in low:
        return "timed"
    if f".{AI_SUBTITLES}." in low:
        return "generated"
    return None


# Whisper names languages with two letters, our tracks with three.
TWO_TO_THREE = {
    "en": "eng", "es": "spa", "fr": "fra", "de": "deu", "it": "ita", "pt": "por", "nl": "nld", "sv": "swe",
    "no": "nor", "nb": "nor", "da": "dan", "fi": "fin", "pl": "pol", "ru": "rus", "uk": "ukr", "tr": "tur",
    "el": "ell", "cs": "ces", "hu": "hun", "ro": "ron", "ja": "jpn", "ko": "kor", "zh": "zho", "hi": "hin",
    "bn": "ben", "ar": "ara", "he": "heb", "fa": "fas", "th": "tha", "vi": "vie", "id": "ind", "ms": "msa",
    "ta": "tam", "te": "tel", "ur": "urd", "ca": "cat", "hr": "hrv", "sr": "srp", "bg": "bul", "sk": "slk",
}


_FOLD = {"fre": "fra", "ger": "deu", "chi": "zho", "dut": "nld", "cze": "ces", "gre": "ell", "rum": "ron",
         "per": "fas", "slo": "slk", "may": "msa"}       # the two spellings of some codes (as nl_people.lang_key)
KNOWN_THREE = set(TWO_TO_THREE.values())


def lang3(code: object) -> str:
    """A language code as three letters ("en" -> "eng"), or "" when it isn't one we know."""
    c = str(code or "").strip().lower()
    if c in TWO_TO_THREE:
        return TWO_TO_THREE[c]
    c = _FOLD.get(c, c)
    return c if c in KNOWN_THREE else ""


def file_language(name: str) -> str:
    """The language part of a subtitle file name ("Film.en.srt", "Film.sdh.eng.srt"), as three letters, or ""."""
    for part in (name or "").lower().split(".")[1:-1]:
        code = lang3(part)
        if code:
            return code
    return ""


def words_of(text: str) -> List[str]:
    """Plain words of one subtitle line or one heard word: lower case, no tags, cues, speakers or punctuation."""
    text = _TAGS.sub(" ", text or "")
    text = _SPEAKER.sub(" ", text)
    text = _CUES.sub(" ", text).lower().replace("’", "'")
    return _TOKEN.findall(text)


def align(lines: Sequence[Line], heard: Sequence[Word], min_run: int = 2) -> Dict[str, Any]:
    """New times for `lines` from the words in `heard`. Returns {lines: [(start, end, text)], anchored, dropped,
    total, share (anchored / total), shifts: [first, last] or None}."""
    lines = list(lines)
    total = len(lines)
    empty = {"lines": [], "anchored": 0, "dropped": 0, "total": total, "share": 0.0, "shifts": None}
    if not lines or not heard:
        return empty

    # 1. plain words, each remembering its line and place in that line
    sub_tokens: List[str] = []
    owners: List[Tuple[int, int, int]] = []           # (line, position, words in line)
    for i, (_s, _e, text) in enumerate(lines):
        ws = words_of(text)
        for p, w in enumerate(ws):
            sub_tokens.append(w)
            owners.append((i, p, len(ws)))
    heard_tokens: List[str] = []
    heard_times: List[float] = []
    for start, _end, word in heard:
        for w in words_of(word):
            heard_tokens.append(w)
            heard_times.append(float(start))
    if not sub_tokens or not heard_tokens:
        return empty

    # 2. line the two lists up
    deltas: Dict[int, List[float]] = {}
    matcher = difflib.SequenceMatcher(None, sub_tokens, heard_tokens, autojunk=False)
    for a, b, size in matcher.get_matching_blocks():
        if size < min_run:
            continue
        for k in range(size):
            i, p, n = owners[a + k]
            start, end, _text = lines[i]
            old = start + (end - start) * (p / max(1, n))
            deltas.setdefault(i, []).append(heard_times[b + k] - old)

    # 3. anchors, without lone false matches
    anchors = sorted((i, median(d)) for i, d in deltas.items())
    kept: List[Tuple[int, float]] = []
    for n, (i, s) in enumerate(anchors):
        prev_s = anchors[n - 1][1] if n > 0 else None
        next_s = anchors[n + 1][1] if n + 1 < len(anchors) else None
        near = [x for x in (prev_s, next_s) if x is not None]
        if near and all(abs(s - x) > 2.0 for x in near):
            continue
        kept.append((i, s))
    if not kept:
        return empty
    shift_of: Dict[int, Optional[float]] = {i: s for i, s in kept}

    # 4. the lines in between
    for n in range(len(kept) + 1):
        a = kept[n - 1] if n > 0 else None
        b = kept[n] if n < len(kept) else None
        lo = a[0] + 1 if a else 0
        hi = b[0] if b else total
        for i in range(lo, hi):
            start, end, _text = lines[i]
            if a is None or b is None:
                shift_of[i] = (b or a)[1]
                continue
            sa, sb = a[1], b[1]
            if abs(sa - sb) <= 1.0:
                a_start, b_start = lines[a[0]][0], lines[b[0]][0]
                f = (start - a_start) / (b_start - a_start) if b_start > a_start else 0.5
                shift_of[i] = sa + (sb - sa) * min(1.0, max(0.0, f))
                continue
            gap_from = lines[a[0]][1] + sa - 0.5          # end of anchor a, new time
            gap_to = lines[b[0]][0] + sb + 0.5            # start of anchor b, new time

            def fits(s: float) -> bool:
                return start + s >= gap_from and end + s <= gap_to

            fit_a, fit_b = fits(sa), fits(sb)
            if fit_a and fit_b:
                closer_a = (start - lines[a[0]][0]) <= (lines[b[0]][0] - start)
                shift_of[i] = sa if closer_a else sb
            elif fit_a or fit_b:
                shift_of[i] = sa if fit_a else sb
            else:
                shift_of[i] = None                         # a scene this copy doesn't have

    # 5. in order, no overlaps
    out: List[List[Any]] = []
    for i, (start, end, text) in enumerate(lines):
        s = shift_of.get(i)
        if s is None or end + s <= 0:
            continue
        out.append([max(0.0, start + s), end + s, text])
    out.sort(key=lambda x: x[0])
    for n in range(len(out) - 1):
        if out[n][1] > out[n + 1][0]:
            out[n][1] = max(out[n][0] + 0.2, out[n + 1][0] - 0.01)
    dropped = total - len(out)
    return {
        "lines": [(round(s, 3), round(e, 3), t) for s, e, t in out],
        "anchored": len(kept), "dropped": dropped, "total": total,
        "share": len(kept) / total,
        "shifts": [round(kept[0][1], 2), round(kept[-1][1], 2)],
    }


def lines_from_segments(segments: Sequence[Line], words: Sequence[Word], max_chars: int = 84,
                        max_seconds: float = 6.0) -> List[Line]:
    """Subtitle lines from what the model heard ("AI subtitles"): its sentences, split on word times when one is
    longer than two short rows or stays on screen too long."""
    out: List[Line] = []
    word_list = sorted(words, key=lambda w: w[0])
    for start, end, text in segments:
        text = " ".join((text or "").split())
        if not text:
            continue
        if len(text) <= max_chars and end - start <= max_seconds:
            out.append((start, end, text))
            continue
        inside = [w for w in word_list if w[0] >= start - 0.05 and w[1] <= end + 0.05 and w[2].strip()]
        if not inside:
            out.append((start, end, text))
            continue
        chunk: List[Word] = []
        for w in inside:
            candidate = " ".join(x[2].strip() for x in chunk + [w])
            if chunk and (len(candidate) > max_chars or w[1] - chunk[0][0] > max_seconds):
                out.append((chunk[0][0], chunk[-1][1], " ".join(x[2].strip() for x in chunk)))
                chunk = []
            chunk.append(w)
        if chunk:
            out.append((chunk[0][0], chunk[-1][1], " ".join(x[2].strip() for x in chunk)))
    return out


def wrap(text: str, width: int = 42) -> str:
    """At most two rows for a long line, split near the middle at a space."""
    text = " ".join(text.split())
    if len(text) <= width:
        return text
    mid = len(text) // 2
    left, right = text.rfind(" ", 0, mid + 1), text.find(" ", mid)
    cut = left if left > 0 and (right < 0 or mid - left <= right - mid) else right
    return text if cut <= 0 else text[:cut] + "\n" + text[cut + 1:]


def to_srt(lines: Sequence[Line]) -> str:
    def stamp(t: float) -> str:
        ms = int(round(max(0.0, t) * 1000))
        h, ms = divmod(ms, 3_600_000)
        m, ms = divmod(ms, 60_000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    parts = []
    for n, (start, end, text) in enumerate(lines, 1):
        parts.append(f"{n}\n{stamp(start)} --> {stamp(end)}\n{text}\n")
    return "\n".join(parts)
