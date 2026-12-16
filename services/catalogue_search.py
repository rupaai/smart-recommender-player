"""
Catalogue title search (services/catalogue_search.py)

Powers search-to-rate (design doc §1): type a few letters in the Rate tab,
pick a film or show, rate it.

Matching is accent- and punctuation-insensitive ("amelie" finds "Amélie",
"spiderman" finds "Spider-Man"), over both the title and the original title.
Ranking: exact → starts with → a word starts with → contains → all words
present, then most-voted first.

The index is a plain in-memory list (about 50k short strings, a few MB),
built on first use and rebuilt whenever the catalogue's row count or
highest id changes. Scanning it is a few
milliseconds even on a Pi, and SQLite can't do accent-insensitive LIKE.

Season words ("scrubs season 2", "scrubs s2", "scrubs 2x05") are split off by `split_season`, so the
title is searched alone. When nothing matches, `close_ids` finds the nearest spellings ("scurbs" ->
Scrubs) with RapidFuzz (plain string distance, no model, free), popular titles first among near ties.

Titles that aren't in the catalogue can be found on TMDB and imported
(`tmdb_search`, `tmdb_import`). Those need TMDB_API_KEY and internet.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

import requests
from rapidfuzz import fuzz, process

TMDB_BASE = "https://api.themoviedb.org/3"
IMAGE_BASE_URL = "https://image.tmdb.org/t/p/w500"

_NON_ALNUM = re.compile(r"[^a-z0-9]+")

# Season and episode words after a title, on normalised text. Order matters: the longer forms first.
_SEASON_PATTERNS = [
    re.compile(r"\bs(\d{1,2}) ?e(\d{1,3})$"),                                        # s02e05, s2 e5
    re.compile(r"\b(\d{1,2})x(\d{1,3})$"),                                            # 2x05
    re.compile(r"\b(?:season|series) (\d{1,2})(?: (?:episode|ep|e) (\d{1,3}))?$"),   # season 2 (episode 5)
    re.compile(r"\bs(\d{1,2})$"),                                                     # s2
]
# Close matches: candidates from a fast first pass, then a fuller score; below CLOSE_MIN is not offered.
CLOSE_POOL = 300
CLOSE_MIN = 80.0
_CLOSE_NOISE = {"the", "a", "an", "and", "of"}


def normalise(text: Optional[str]) -> str:
    """'Amélie & Co.' -> 'amelie and co'. Lowercase ASCII words, single spaces."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ").replace("'", "").replace("’", "")
    return " ".join(_NON_ALNUM.split(text)).strip()


def split_season(query: Optional[str]) -> Tuple[str, Optional[int], Optional[int]]:
    """'Scrubs Season 2' -> ('scrubs', 2, None); 'scrubs s02e05' -> ('scrubs', 2, 5); 'Scrubs' -> ('scrubs', None, None).
    Returns the normalised title part. Season words alone (nothing before them) are left as they are."""
    q = normalise(query)
    for pattern in _SEASON_PATTERNS:
        m = pattern.search(q)
        if m and len(q[: m.start()].strip()) >= 2:
            episode = m.group(2) if m.lastindex and m.lastindex >= 2 else None
            return q[: m.start()].strip(), int(m.group(1)), int(episode) if episode else None
    return q, None, None


def close_score(query: str, title: str) -> float:
    """How close a typed (normalised) text is to a title, 0-100: the whole title, its start ("hary poter" for
    "Harry Potter and the..."), or word by word ("harry poter chamber"). Short noise words don't count."""
    if not query or not title:
        return 0.0
    best = max(fuzz.ratio(query, title), fuzz.ratio(query, title[: len(query) + 1]) - 2)
    qwords = [w for w in query.split() if w not in _CLOSE_NOISE] or query.split()
    twords = title.split()
    if qwords and twords:
        per_word = [max(fuzz.ratio(w, t) for t in twords) for w in qwords]
        best = max(best, sum(per_word) / len(per_word) - 1)
    return best


def _squash(text: str) -> str:
    return text.replace(" ", "")


def match_rank(query: str, title: str) -> Optional[int]:
    """0 exact, 1 starts with, 2 a word starts with, 3 contains, 4 all words
    present in any order, None = no match. Both arguments already normalised."""
    if not query or not title:
        return None
    if title == query or _squash(title) == _squash(query):
        return 0
    if title.startswith(query) or _squash(title).startswith(_squash(query)):
        return 1
    if f" {query}" in f" {title}":
        return 2
    if query in title or _squash(query) in _squash(title):
        return 3
    words = query.split()
    if len(words) > 1 and all(w in title for w in words):
        return 4
    return None


class CatalogueSearch:
    def __init__(self, db: Any):
        self.db = db
        self._index: Optional[List[Tuple[int, str, str, str, int]]] = None
        self._signature: Optional[Tuple[Any, ...]] = None
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        with self._lock:
            self._index = None

    def _load(self) -> List[Tuple[int, str, str, str, int]]:
        with self._lock:
            with self.db.get_connection() as conn:
                # Rebuild when titles were added or removed elsewhere (scanner,
                # enricher, imports). COUNT + MAX(id) on the primary key is ~1 ms.
                signature = tuple(conn.execute("SELECT COUNT(*), MAX(id) FROM media_items").fetchone())
                if self._index is None or signature != self._signature:
                    self._signature = signature
                    rows = conn.execute(
                        "SELECT id, media_type, title, original_title, COALESCE(vote_count, 0) "
                        "FROM media_items WHERE title IS NOT NULL"
                    ).fetchall()
                    self._index = [
                        (r[0], r[1] or "movie", normalise(r[2]), normalise(r[3]), max(int(r[4] or 0), 0))
                        for r in rows
                    ]
            return self._index

    def search_ids(self, query: str, media_type: str = "all", limit: int = 10) -> List[int]:
        q = normalise(query)
        if len(q) < 2:
            return []
        hits: List[Tuple[int, int, int]] = []
        for item_id, mtype, title, original, votes in self._load():
            if media_type in ("movie", "tv") and mtype != media_type:
                continue
            ranks = [r for r in (match_rank(q, title), match_rank(q, original)) if r is not None]
            if ranks:
                hits.append((min(ranks), -votes, item_id))
        hits.sort()
        return [item_id for _, _, item_id in hits[:limit]]

    def close_ids(self, query: str, media_type: str = "all", limit: int = 10) -> List[int]:
        """Nearest spellings when nothing matches ("scurbs" -> Scrubs), best first, popular first on near ties."""
        q = normalise(query)
        if len(q) < 3:
            return []
        index = [row for row in self._load() if media_type not in ("movie", "tv") or row[1] == media_type]
        if not index:
            return []
        choices = {i: (row[2], row[3]) for i, row in enumerate(index)}
        pool = set()
        for field in (0, 1):
            names = {i: names[field] for i, names in choices.items() if names[field]}
            for _, _, i in process.extract(q, names, scorer=fuzz.WRatio, limit=CLOSE_POOL, score_cutoff=60):
                pool.add(i)
        scored = []
        for i in pool:
            item_id, _, title, original, votes = index[i]
            score = max(close_score(q, title), close_score(q, original))
            if score >= CLOSE_MIN:
                # Near ties go to the better known title: up to 4 points for 10k+ votes.
                scored.append((score + min(4.0, len(str(votes)) - 1 if votes else 0.0), votes, item_id))
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        return [item_id for _, _, item_id in scored[:limit]]

    def search(self, query: str, media_type: str = "all", limit: int = 10,
               profile_id: Optional[int] = None, close_ok: bool = False) -> List[Dict[str, Any]]:
        """Results with what the card needs: poster, meta, in-library flag and
        this profile's existing verdict (so the dropdown can say "you: 8/10").
        `close_ok`: when nothing matches, return the nearest spellings, each marked `close_match`."""
        ids = self.search_ids(query, media_type, limit)
        close = False
        if not ids and close_ok:
            ids, close = self.close_ids(query, media_type, limit), True
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self.db.get_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT mi.id, mi.media_type, mi.tmdb_id, mi.title, mi.original_title,
                       mi.release_year, mi.genres, mi.runtime, mi.rating, mi.vote_count,
                       mi.poster_url, mi.overview, mi.imdb_rating, mi.rt_score,
                       EXISTS(SELECT 1 FROM media_sources ms WHERE ms.media_item_id = mi.id) AS in_library
                FROM media_items mi WHERE mi.id IN ({marks})
                """,
                ids,
            ).fetchall()
            mine: Dict[int, Dict[str, Any]] = {}
            if profile_id is not None:
                for v in conn.execute(
                    f"SELECT media_item_id, status, user_rating FROM watch_history "
                    f"WHERE profile_id = ? AND media_item_id IN ({marks})",
                    (profile_id, *ids),
                ).fetchall():
                    mine[v[0]] = {"status": v[1], "user_rating": v[2]}
        by_id = {r["id"]: dict(r) for r in rows}
        out = []
        for item_id in ids:
            item = by_id.get(item_id)
            if item:
                item["my_verdict"] = mine.get(item_id)
                item["close_match"] = close
                out.append(item)
        return out


# ---------------------------------------------------------------------------
# TMDB fallback: "Not in the catalogue? Find it on TMDB"
# ---------------------------------------------------------------------------

def _tmdb_get(api_key: str, path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    try:
        resp = requests.get(f"{TMDB_BASE}{path}", params={"api_key": api_key, **(params or {})}, timeout=10)
    except requests.RequestException:
        return None
    return resp.json() if resp.status_code == 200 else None


def tmdb_search(api_key: str, db: Any, query: str, media_type: str = "all", limit: int = 8) -> List[Dict[str, Any]]:
    """Movies and shows on TMDB matching the text. Each result says whether it
    is already in the catalogue (`catalogue_id`)."""
    data = _tmdb_get(api_key, "/search/multi", {"query": query, "include_adult": "false"})
    if data is None:
        raise RuntimeError("TMDB is unreachable (check TMDB_API_KEY and internet).")
    results = []
    for r in data.get("results") or []:
        mtype = r.get("media_type")
        if mtype not in ("movie", "tv") or (media_type in ("movie", "tv") and mtype != media_type):
            continue
        date = r.get("release_date") or r.get("first_air_date") or ""
        results.append({
            "media_type": mtype,
            "tmdb_id": r["id"],
            "title": r.get("title") or r.get("name"),
            "release_year": int(date[:4]) if date[:4].isdigit() else None,
            "poster_url": f"{IMAGE_BASE_URL}{r['poster_path']}" if r.get("poster_path") else None,
            "vote_count": r.get("vote_count") or 0,
            "overview": r.get("overview"),
        })
        if len(results) >= limit:
            break
    if results:
        with db.get_connection() as conn:
            for res in results:
                row = conn.execute(
                    "SELECT id FROM media_items WHERE media_type = ? AND tmdb_id = ?",
                    (res["media_type"], res["tmdb_id"]),
                ).fetchone()
                res["catalogue_id"] = row[0] if row else None
    return results


def tmdb_details_to_row(data: Dict[str, Any], media_type: str) -> Dict[str, Any]:
    date = data.get("release_date") or data.get("first_air_date") or ""
    genres = data.get("genres") or []
    if media_type == "movie":
        countries = [c.get("iso_3166_1") for c in data.get("production_countries") or [] if c.get("iso_3166_1")]
        runtime = data.get("runtime")
    else:
        countries = list(data.get("origin_country") or [])
        runs = data.get("episode_run_time") or []
        runtime = runs[0] if runs else None
    return {
        "media_type": media_type,
        "tmdb_id": data["id"],
        "title": data.get("title") or data.get("name"),
        "original_title": data.get("original_title") or data.get("original_name"),
        "release_year": int(date[:4]) if date[:4].isdigit() else None,
        "overview": data.get("overview"),
        "genres": ", ".join(g["name"] for g in genres if g.get("name")) or None,
        "genre_ids": ", ".join(str(g["id"]) for g in genres if g.get("id")) or None,
        "rating": round(float(data.get("vote_average") or 0.0), 1),
        "vote_count": data.get("vote_count") or 0,
        "runtime": runtime,
        "poster_url": f"{IMAGE_BASE_URL}{data['poster_path']}" if data.get("poster_path") else None,
        "original_language": data.get("original_language"),
        "origin_country": ",".join(countries) or None,
    }


def tmdb_import(api_key: str, db: Any, media_type: str, tmdb_id: int) -> int:
    """Adds one TMDB title to the catalogue (no-op if present). Returns its id."""
    if media_type not in ("movie", "tv"):
        raise ValueError("media_type must be 'movie' or 'tv'")
    data = _tmdb_get(api_key, f"/{media_type}/{int(tmdb_id)}")
    if data is None:
        raise RuntimeError("TMDB lookup failed (unknown id, or TMDB unreachable).")
    row = tmdb_details_to_row(data, media_type)
    db.upsert_catalogue_items([row])
    with db.get_connection() as conn:
        found = conn.execute(
            "SELECT id FROM media_items WHERE media_type = ? AND tmdb_id = ?", (media_type, row["tmdb_id"])
        ).fetchone()
        if data.get("tagline"):
            conn.execute("UPDATE media_items SET tagline = COALESCE(tagline, ?) WHERE id = ?",
                         (data["tagline"], found[0]))
        # upsert only fills vote_count via its origin backfill; set it outright here.
        conn.execute("UPDATE media_items SET vote_count = MAX(COALESCE(vote_count, 0), ?) WHERE id = ?",
                     (row["vote_count"], found[0]))
    return int(found[0])
