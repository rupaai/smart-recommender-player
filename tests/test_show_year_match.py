"""
Same-named shows and episodes downloaded one by one (tests/test_show_year_match.py).

Scrubs (2001) and the Scrubs revival (2026) share a name. A 2026 episode must land on the 2026 show
(catalogue item, folder, Jellyfin TMDB tag), never on the 2001 one, and episodes downloaded one at a
time must end up together in one season of one show. Offline: no network, no libtorrent.

    uv run python tests/test_show_year_match.py
"""

import os
import shutil
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import DatabaseManager  # noqa: E402
from services import nl_new_episodes as ne  # noqa: E402
from services.torrent_service import _release_year, organize_media_files  # noqa: E402

failures = []


def check(label, condition, detail=""):
    if condition:
        print(f"  ✅ {label}")
    else:
        print(f"  ❌ {label} — got: {detail}")
        failures.append(label)


def make_file(path, size=2048):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"0" * size)


def item_of(db, path):
    with db.get_connection() as conn:
        row = conn.execute("SELECT media_item_id FROM media_sources WHERE file_path = ?", (path,)).fetchone()
    return row[0] if row else None


def test_release_year():
    print("the year in a release name")
    check("revival with dots", _release_year("Scrubs.2026.S01E03.1080p.WEB.h264-ETHEL.mkv") == 2026)
    check("year in brackets", _release_year("Scrubs (2026) S01E01 720p") == 2026)
    check("film year", _release_year("They.Live.1988.REMASTERED.1080p.BluRay") == 1988)
    check("no year", _release_year("Scrubs.S01E03.720p.HDTV") is None)
    check("a title that is a year is not a year", _release_year("1923.S01E01.1080p") is None)
    check("a year after a year-title is", _release_year("1923.2022.S01E01.1080p") == 2022)
    check("a year after the quality words is ignored", _release_year("Scrubs.S01E03.1080p.2026") is None)


def setup_db(tmp):
    db = DatabaseManager(os.path.join(tmp, "cat.db"))
    db.upsert_catalogue_items([
        {"media_type": "tv", "tmdb_id": 4556, "title": "Scrubs", "release_year": 2001},
        {"media_type": "tv", "tmdb_id": 99901, "title": "Scrubs", "release_year": 2026},
    ])
    with db.get_connection() as conn:
        rows = conn.execute("SELECT id, release_year FROM media_items WHERE title = 'Scrubs'").fetchall()
    ids = {r[1]: r[0] for r in rows}
    return db, ids[2001], ids[2026]


def test_catalogue(tmp):
    print("which catalogue show a release belongs to")
    db, old, new = setup_db(tmp)
    check("both shows are in the test catalogue", old and new and old != new, (old, new))
    check("Scrubs 2026 -> the 2026 show", db.get_or_create_media_item("Scrubs", 2026, "tv") == new)
    check("Scrubs 2001 -> the 2001 show", db.get_or_create_media_item("Scrubs", 2001, "tv") == old)
    check("a year either side still matches", db.get_or_create_media_item("Scrubs", 2025, "tv") == new)
    check("no year -> the original show", db.get_or_create_media_item("Scrubs", None, "tv") == old)
    stub = db.get_or_create_media_item("Scrubs", 2040, "tv")
    check("another year makes its own stub, never the old show", stub not in (old, new), stub)
    check("the same release again finds that stub", db.get_or_create_media_item("Scrubs", 2040, "tv") == stub)

    _, src = db.register_source_file("/x/a.mkv", "Scrubs", 2026, "tv", 1, 1, media_item_id=new)
    check("a file of a known item stays on it", item_of(db, "/x/a.mkv") == new)
    db.register_source_file("/x/b.mkv", "Scrubs", 2026, "tv", 1, 2)
    check("a show file with a year goes to that year's show (was: the first Scrubs)", item_of(db, "/x/b.mkv") == new)
    db.register_source_file("/x/c.mkv", "Scrubs", None, "tv", 1, 3)
    check("no year: the show that already has files", item_of(db, "/x/c.mkv") == new)
    return db, old, new


def test_one_by_one(tmp):
    print("episodes downloaded one by one end up in one season of one show")
    db, old, new = setup_db(tmp)
    shows = os.path.join(tmp, "Shows")
    movies = os.path.join(tmp, "Movies")
    paths = []
    for e in (1, 2, 3):
        staging = os.path.join(tmp, "dl", f"d{e}")
        make_file(os.path.join(staging, f"Scrubs.2026.S01E0{e}.1080p.WEB.h264-GRP", f"Scrubs.2026.S01E0{e}.1080p.WEB.h264-GRP.mkv"))
        paths += organize_media_files(staging, movies, shows, "Scrubs", 2026, "tv", db=db,
                                      copy_suffix=f"d{e}", media_item_id=new, tmdb_id=99901)
    folder = os.path.join(shows, "Scrubs (2026) [tmdbid-99901]", "Season 01")
    check("all three in one folder, tagged with the TMDB id for Jellyfin",
          len(paths) == 3 and all(os.path.dirname(p) == folder for p in paths), paths)
    check("all three on the 2026 show", {item_of(db, p) for p in paths} == {new}, {item_of(db, p) for p in paths})
    check("none on the 2001 show", all(item_of(db, p) != old for p in paths))

    print("a show that already has a plain folder keeps it")
    plain = os.path.join(shows, "Scrubs (2001)", "Season 01")
    os.makedirs(plain)
    staging = os.path.join(tmp, "dl", "old")
    make_file(os.path.join(staging, "Scrubs.S01E05.720p.mkv"))
    out = organize_media_files(staging, movies, shows, "Scrubs", 2001, "tv", db=db, media_item_id=old, tmdb_id=4556)
    check("filed in the existing folder", out and os.path.dirname(out[0]) == plain, out)
    check("on the 2001 show", item_of(db, out[0]) == old)


def test_relink(tmp):
    print("files already attached to the wrong show move back at start-up")
    db, old, new = setup_db(tmp)
    with db.get_connection() as conn:
        for path in ("/media/Shows/Scrubs (2026)/Season 01/Scrubs - S01E01.mkv",
                     "/media/Shows/Scrubs (2026) [tmdbid-99901]/Season 01/Scrubs - S01E02.mkv",
                     "/media/Shows/Scrubs (2001)/Season 01/Scrubs - S01E01.mkv"):
            conn.execute("INSERT INTO media_sources (media_item_id, source_type, file_path, parsed_title, season_number,"
                         " episode_number) VALUES (?, 'local', ?, 'Scrubs', 1, 1)", (old, path))
    moved = db.relink_show_files_by_folder()
    check("two 2026 files moved", moved == 2, moved)
    check("by the folder year", item_of(db, "/media/Shows/Scrubs (2026)/Season 01/Scrubs - S01E01.mkv") == new)
    check("by the TMDB tag", item_of(db, "/media/Shows/Scrubs (2026) [tmdbid-99901]/Season 01/Scrubs - S01E02.mkv") == new)
    check("the 2001 file stays", item_of(db, "/media/Shows/Scrubs (2001)/Season 01/Scrubs - S01E01.mkv") == old)
    check("running again moves nothing", db.relink_show_files_by_folder() == 0)


class FakeTMDB:
    def __call__(self, path, params=None):
        if path == "/tv/99901":
            return {"id": 99901, "name": "Scrubs", "first_air_date": "2026-02-25"}
        if path == "/tv/4556":
            return {"id": 4556, "name": "Scrubs", "first_air_date": "2001-10-02"}
        if path == "/search/tv":
            return {"results": [{"id": 4556, "name": "Scrubs", "first_air_date": "2001-10-02"},
                                {"id": 99901, "name": "Scrubs", "first_air_date": "2026-02-25"}]}
        return None


class FakeSearcher:
    def __init__(self):
        self.queries = []

    def search(self, query, media_type="movie", sort=None, sort_by_size=True):
        self.queries.append(query)
        names = ["Scrubs.S01E01.720p.HDTV", "Scrubs.2026.S01E01.1080p.WEB", "Scrubs 2001 S01E01 DVDRip"]
        return [{"name": n, "quality": "1080p", "seeds": 30, "score": 90 - i,
                 "magnet": f"magnet:?xt=urn:btih:{i:040d}"} for i, n in enumerate(names)]


def test_copies(tmp):
    print("copies for a show that shares its name")
    m = ne.copy_matches
    check("a copy naming the show's year", m("Scrubs.2026.S01E01.1080p", "Scrubs", 1, 1, 2026))
    check("a copy naming another year is another show", not m("Scrubs.2001.S01E01", "Scrubs", 1, 1, 2026))
    check("old copies drop the revival", not m("Scrubs.2026.S01E01", "Scrubs", 1, 1, 2001))
    check("no year is fine without a namesake", m("Scrubs.S01E01", "Scrubs", 1, 1, 2001))
    check("no year is dropped when an older show has the name", not m("Scrubs.S01E01", "Scrubs", 1, 1, 2026, needs_year=True))
    check("a year that is the title is not a year", m("1923.S01E01.1080p", "1923", 1, 1, 2022))
    check("season packs too", m("Scrubs.2026.S01.1080p", "Scrubs", 1, None, 2026)
          and not m("Scrubs.S01.1080p", "Scrubs", 1, None, 2026, needs_year=True))

    db, old, new = setup_db(tmp)
    searcher = FakeSearcher()
    svc = ne.NewEpisodes(db, FakeTMDB(), {}, searcher=searcher, today=lambda: date(2026, 12, 11))
    names = [c["name"] for c in svc.copies(99901, 1, 1)]
    check("the revival searches with its year", searcher.queries[-1] == "Scrubs 2026 S01E01", searcher.queries[-1])
    check("the revival is offered only its own copies", names == ["Scrubs.2026.S01E01.1080p.WEB"], names)
    names = [c["name"] for c in svc.copies(4556, 1, 1)]
    check("the original searches as before", searcher.queries[-1] == "Scrubs S01E01", searcher.queries[-1])
    check("the original never gets the revival's copy", "Scrubs.2026.S01E01.1080p.WEB" not in names and len(names) == 2, names)


def main():
    test_release_year()
    for fn in (test_catalogue, test_one_by_one, test_relink, test_copies):
        tmp = tempfile.mkdtemp(prefix="show_year_")
        try:
            fn(tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if failures:
        print(f"\n{len(failures)} FAILED: {failures}")
        sys.exit(1)
    print("\nAll same-named show tests passed")


if __name__ == "__main__":
    main()
