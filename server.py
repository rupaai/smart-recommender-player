"""
Northern Lights server: builds the FastAPI app from the route files in web/routes/
and starts it. The shared objects live in web/state.py; see web/README.md.
"""


from __future__ import annotations

import asyncio
import time

# Secrets from Homelab (/run/secrets) go into the environment before anything reads it.
from services import homelab_secrets
from services.app_version import app_version

homelab_secrets.load()

# Python logging prints one JSON line per record, with levels, so Homelab's Logs can read it.
# Needs no token. Called before anything else sets up logging.
import homelab.logs

homelab.logs.setup("INFO")

import uvicorn
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from services.admin_api import build_router as build_admin_router
from services.media_cleanup import FIRST_RUN_DELAY, RUN_EVERY
from services import nl_auto_episodes as auto_episodes_job
from services import nl_auto_subtitles as auto_subtitles_job
from services import nl_subtitle_sync as subtitle_sync_job
from services import title_scores as title_scores_job
from services.torrent_service import (
    downloads_store,
)
from web import state
from web.helpers import get_local_ip
from web.routes import (
    core,
    discover,
    nl_admin,
    nl_get,
    nl_library,
    nl_new,
    nl_pages,
    nl_picks,
    nl_play,
    nl_type,
    nl_viewer,
    ratings,
    torrents,
    watch,
)

app = FastAPI(title="Smart Movie & TV Streamer & Recommender", version=app_version())

# Mac -> server admin routes (export, catalogue patch, model bundles); 404 unless ADMIN_TOKEN is set.
app.include_router(build_admin_router(lambda: state.db.db_path, state.reload_models))


@app.on_event("startup")
async def resume_downloads() -> None:
    """Starts again the downloads that were running when the app stopped, and removes staging folders
    that no stored download owns."""
    try:
        pending = await asyncio.to_thread(state.download_requests.unfinished)
        owned = await asyncio.to_thread(state.download_requests.download_ids)
        await asyncio.to_thread(state.torrent_downloader.remove_orphan_staging, owned)
        for r in pending:
            did = r["download_id"]
            downloads_store[did] = {"download_id": did, "movie_id": r["movie_id"], "status": "connecting",
                                    "progress": 0.0, "error": None, "name": r["title"],
                                    "media_type": r["media_type"], "created_at": time.time()}
            asyncio.create_task(state.run_download(did, r["movie_id"], r["magnet"], r["title"], r["media_type"]))
        if pending:
            print(f"[Downloader] Resuming {len(pending)} download(s) from before the restart.", flush=True)
    except Exception as e:
        print(f"[Downloader] Could not resume downloads ({e}); server continues.", flush=True)


LEFTOVER_CHECK_EVERY = 3600   # seconds between checks for stopped downloads' leftover files


def running_download_ids() -> set:
    """Downloads still going (in memory, or started and not yet ended in the database)."""
    running = {str(k) for k, d in list(downloads_store.items())
               if str(d.get("status") or "").split(".")[-1] not in ("error", "cancelled", "completed")}
    return running | {str(r["download_id"]) for r in state.download_requests.unfinished()}


def remove_stopped_leftovers() -> list:
    hours = float((state.config.get("torrent") or {}).get("leftover_hours", 6) or 0)
    return state.torrent_downloader.remove_stopped_leftovers(running_download_ids(), hours)


@app.on_event("startup")
async def start_leftover_cleanup() -> None:
    """Every hour, deletes the partial files of downloads that were stopped or failed some hours ago
    (torrent.leftover_hours), so they don't eat into the media limit."""
    async def loop() -> None:
        while True:
            await asyncio.sleep(LEFTOVER_CHECK_EVERY)
            try:
                await asyncio.to_thread(remove_stopped_leftovers)
            except Exception as e:  # noqa: BLE001
                print(f"[Downloader] Leftover cleanup skipped ({e}); trying again in an hour.", flush=True)

    asyncio.create_task(loop())


@app.on_event("startup")
async def relink_show_files() -> None:
    """Puts show files that were attached to an older show with the same name (Scrubs 2001 instead of
    Scrubs 2026) back on the right show, by their folder or the download's release name
    (services/show_year_repair.py). Quick, and does nothing when all is right."""
    try:
        done = await asyncio.to_thread(state.show_year_repair.run)
        if done["relinked"] or done["moved"]:
            print(f"[Library] Show repair: {done['relinked']} file(s) re-linked by folder, "
                  f"{done['moved']} moved to the show their download named.", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"[Library] Show file check skipped ({e}); server continues.", flush=True)


@app.on_event("startup")
async def start_wishmatch() -> None:
    """Asks Ollama (if configured) to download Wishmatch's wish-reader model once, in the background."""
    try:
        state.wishmatch_movies.start()
    except Exception as e:  # noqa: BLE001
        print(f"[Wishmatch] Wish reader setup skipped ({e}); the word lookup still works.", flush=True)


@app.on_event("startup")
async def start_media_cleanup() -> None:
    """Once a day (the first time 10 minutes after start), when media_cleanup.enabled is on."""
    if not state.media_cleanup.public()["enabled"]:
        return

    async def loop() -> None:
        await asyncio.sleep(FIRST_RUN_DELAY)
        while True:
            await asyncio.to_thread(state.media_cleanup.run_once)
            await asyncio.sleep(RUN_EVERY)

    asyncio.create_task(loop())


@app.on_event("startup")
async def start_title_scores() -> None:
    """Once a day, IMDb numbers from TMDB and scores from OMDb (title_scores: in the settings; prod only)."""
    if not title_scores_job.runs_here(state.title_scores.cfg):
        return

    async def loop() -> None:
        await asyncio.sleep(title_scores_job.FIRST_RUN_DELAY)
        while True:
            try:
                await asyncio.to_thread(state.title_scores.run_once)
            except Exception as e:  # noqa: BLE001
                print(f"[TitleScores] Run failed ({type(e).__name__}: {e}); trying again tomorrow.", flush=True)
            await asyncio.sleep(title_scores_job.RUN_EVERY)

    asyncio.create_task(loop())


@app.on_event("startup")
async def start_auto_episodes() -> None:
    """Every few hours, the next episodes of the shows you watch, one at a time in order (auto_episodes:)."""
    if not auto_episodes_job.runs_here(state.nl_auto_episodes.cfg):
        return

    async def loop() -> None:
        await asyncio.sleep(auto_episodes_job.FIRST_RUN_DELAY)
        while True:
            try:
                await nl_new.auto_episodes_once()
            except Exception as e:  # noqa: BLE001
                print(f"[AutoEpisodes] Look failed ({type(e).__name__}: {e}); trying again later.", flush=True)
            await asyncio.sleep(float(state.nl_auto_episodes.cfg["check_hours"]) * 3600)

    asyncio.create_task(loop())


@app.on_event("startup")
async def start_auto_subtitles() -> None:
    """Every few minutes, new films and episodes with no subtitle in our language get some, one at a time;
    a few older ones each night (auto_subtitles: in the settings; prod only)."""
    if not auto_subtitles_job.runs_here(state.auto_subtitles.cfg):
        return
    if not (state.transcriber.available() and subtitle_sync_job.tools_installed()):
        print("[AutoSubs] Off: speech to text (faster-whisper) or ffmpeg isn't installed here.", flush=True)
        return
    state.auto_subtitles.start()

    async def loop() -> None:
        await asyncio.sleep(auto_subtitles_job.FIRST_RUN_DELAY)
        while True:
            try:
                added = await asyncio.to_thread(state.auto_subtitles.scan)
                if added["new"] or added["older"]:
                    print(f"[AutoSubs] Queued {added['new']} new and {added['older']} older items.", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"[AutoSubs] Look failed ({type(e).__name__}: {e}); trying again later.", flush=True)
            await asyncio.sleep(float(state.auto_subtitles.cfg["check_minutes"]) * 60)

    asyncio.create_task(loop())


@app.on_event("startup")
async def setup_jellyfin_libraries() -> None:
    """Idempotently ensures the dedicated Movies / TV Shows libraries exist.

    Additive-only and fully fault-tolerant: if Jellyfin is offline or not
    configured, the server still boots normally and setup is simply skipped.
    """
    try:
        result = await asyncio.to_thread(state.jellyfin_service.ensure_libraries)
        print(f"[Jellyfin] Libraries ensured: {result}", flush=True)
    except Exception as e:
        print(f"[Jellyfin] Library setup skipped ({e}) — server continues.", flush=True)

app.include_router(core.router)
app.include_router(discover.router)
app.include_router(watch.router)
app.include_router(nl_viewer.router)
app.include_router(nl_play.router)
app.include_router(nl_library.router)
app.include_router(nl_picks.router)
app.include_router(nl_admin.router)
app.include_router(nl_pages.router)
app.include_router(nl_type.router)
app.include_router(nl_new.router)
app.include_router(nl_get.router)
app.include_router(ratings.router)
app.include_router(torrents.router)

app.mount("/static", StaticFiles(directory=state.STATIC_DIR), name="static")


@app.middleware("http")
async def revalidate_static(request: Request, call_next):
    """Phones (iOS Safari, home-screen apps) and the TV app's WebView otherwise keep an old app.js for days,
    since StaticFiles sends no Cache-Control. no-cache still allows the cheap
    ETag check, so an unchanged file costs a 304."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


def run_server(host: str = "0.0.0.0", port: int = 8000) -> None:
    """Launches Uvicorn server for the application."""
    print("=" * 65)
    print(f"🎬 SMART MOVIE & TV STREAMER PWA SERVER RUNNING")
    print(f"📱 Access on your phone:   http://{get_local_ip()}:{port}")
    print(f"💻 Access on your laptop:  http://localhost:{port}")
    print(f"📺 Jellyfin Server:        http://{get_local_ip()}:8096")
    print("=" * 65)
    # log_config=None: uvicorn's own lines go through the JSON handler too, not its plain one.
    uvicorn.run("server:app", host=host, port=port, reload=False, log_config=None)


if __name__ == "__main__":
    run_server()
