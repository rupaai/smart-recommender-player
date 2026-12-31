# Knowledge map

Use this page to find where a feature lives and what to edit to change it. Each section
says what the feature does, which files hold it, which settings tune it, and which tests
check it. For how things work in plain words, see the guides in [docs/guides/](guides/).

**Kept current:** every change to the code updates this page in the same PR (rule in
`AGENTS.md`). If something here is wrong, fix it here.

Quick words used below:
- **route**: a web address the server answers, like `/api/nl/play/12`. Routes live in `web/routes/`.
- **service**: the code that does the work behind a route. Services live in `services/`.
- **setting**: a value in a YAML file you can change without touching code.
- **test**: a script in `tests/` that checks a behaviour. `make check` runs them all.

## The big picture

```mermaid
flowchart LR
  subgraph Screens
    P[Phone / laptop browser]
    TV[Android TV app]
    CC[Chromecast]
  end
  subgraph Server["Server (mars, Docker under Homelab)"]
    R["web/routes/*<br/>(the addresses)"]
    S["services/*<br/>(the work)"]
    WM["packages/wishmatch<br/>(recommender plug-in)"]
    DB[(SQLite catalogue<br/>catalogue_full.db)]
  end
  JF[Jellyfin<br/>plays the files]
  OL[Ollama<br/>reads wishes]
  MAC["Mac: Train button<br/>ops/mac/"]
  P --> R
  TV --> R
  CC --> R
  R --> S
  S --> WM
  S --> DB
  S --> JF
  WM --> OL
  MAC -- model bundle + catalogue patch --> R
```

## Folders at a glance

| Folder or file | What is in it |
|---|---|
| `server.py` | Builds the app from the route files and starts it. Start-up jobs (resume downloads, Wishmatch model, watched cleanup, Jellyfin libraries). |
| `web/` | The HTTP layer. `state.py` = the shared objects (database, Jellyfin, recommenders...). `routes/` = one file per area. See `web/README.md`. |
| `services/` | The logic: recommenders, playback, downloads, people, casting... One file per job. |
| `packages/wishmatch/` | The Wishmatch recommender core. Knows nothing about films; removable and reusable. |
| `database.py` | Every table and every database query. Migrations at the top (`_migrate_vN_*`). |
| `templates/`, `static/` | Web pages. `index.html` + `app.js` = the original app. `nl/` = Northern Lights phone/laptop pages. `nl/tv/` = TV pages. |
| `tv-app/` | The Android TV app (Kotlin). It shows the server's TV pages and plays video with Media3. |
| `config.yaml` | Shared settings with no personal values. |
| `config.local.yaml` | **Your** settings (people, folders). Git ignores it. Copy `config.local.example.yaml`. |
| `homelab/config.yaml` | The settings the server on mars uses (people, `/media` paths, `engine: wishmatch`). |
| `recommender_rules.yaml` | Every recommender word list and weight, for legacy and Wishmatch. |
| `homelab.yaml` | How Homelab runs the app on mars: image, ports, secrets, Jellyfin/Prowlarr/Ollama services. |
| `Dockerfile` | How the server image is built. |
| `ops/mac/` | The Train button and the Mac's admin client (`cc.py`). |
| `training/` | Model building on the Mac (vibe index, MovieLens crowd). |
| `utils/` | One-off and maintenance scripts (catalogue build, backfills, mood tagging, scanner). |
| `tests/` | One script per area, plus `tests/js/` (browser logic) and `tests/mac/` (Train button). |
| `PROJECT_HANDOVER.md` | State of every feature and what is open. Written for Claude, useful for you. |
| `handover/notes/` | Notes waiting to be folded into the handover by a bot. |

## Settings and personal setup

- **What:** which people, folders, server and engine the app uses.
- **Files:** `config.yaml` (shared), `config.local.yaml` (yours, laid on top), `homelab/config.yaml` (mars). Loaded by `services/app_config.py` (`load_config()`).
- **Change it:** to add a person, add a line under `northern_lights.people` (id, name, Jellyfin user, profile 1 or 2). On mars, edit `homelab/config.yaml` in the repo; it is baked into the image, so it needs a PR and a deploy.
- **Secrets** (TMDB key, Jellyfin key, admin token) are never in these files: `.env` locally, Homelab secrets on mars.
- **Tests:** `tests/test_app_config.py`.

## Who's watching (people)

- **What:** the "who's watching?" screen, a cookie per screen, each person's own Jellyfin user and ratings profile, "Both of us".
- **Files:** `services/nl_people.py`; routes `web/routes/nl_viewer.py`; helper `_nl_viewer` in `web/helpers.py`; pages `templates/nl/who.html`, `templates/nl/tv/who.html`.
- **Watched marks:** `POST /api/nl/progress` (`web/routes/nl_play.py`) writes each viewer's position to their Jellyfin user, and Played once they reach the end or 90 percent (`report_progress` in `services/jellyfin_playback.py`, `is_finished` in `services/nl_together.py`). Recently Watched and the watched cleanup read these marks.
- **Per-person settings** (languages, subtitle look, skip length, autoplay, quality cap): `services/nl_settings.py`, `static/nl/prefs.js`, `static/nl/me.js`.
- **Tests:** `tests/test_nl_people.py`, `tests/test_nl_settings.py`.

## Recommendations

### The engine switch
- **What:** picks who answers every recommendation: `wishmatch` or `legacy`.
- **Setting:** `recommender.engine` in `homelab/config.yaml` (mars) or `config.yaml`.
- **Files:** `services/wishmatch_movies/router.py` (`EngineSwitch`). If Wishmatch fails, legacy answers and the log says why.
- **Routes:** `/api/recommend`, `/api/discover/*` (questions), `/api/rec/*` (Wishmatch only), in `web/routes/discover.py`.

### Wishmatch (the main recommender)
- **What:** reads what you typed (the "wish"), picks well-known candidates, asks at most two questions, scores by mood match + both tastes + quality, and says why. Guide: [guides/wishmatch.md](guides/wishmatch.md).
- **Core plug-in** (`packages/wishmatch/wishmatch/`): `wish.py` word lookup, `llm.py` the model's reading and question wording, `candidates.py` the shortlist, `engine.py` scoring and mixing films/shows, `matcher.py` mood match, `profiles.py` taste, `crowd.py` MovieLens fans, `questions.py`, `explain.py` the reasons, `settings.py` defaults, `adapter.py` the contract a project fills in.
- **Film/TV part** (`services/wishmatch_movies/`): `adapter.py` turns catalogue rows into items, `service.py` (`WishmatchMovies`), `session.py` the questions pop-up.
- **Settings:** `wishmatch:` in `recommender_rules.yaml` (weights, candidate counts, film/show mix, the wish-reader model and its wait time, questions).
- **Word list:** `services/vibe_vocab.py` (mood dials and feeling words) plus `wishmatch.lexicon` and `wishmatch.genre_hints` in `recommender_rules.yaml`. A word that does nothing goes there.
- **Today's picks** (from what you watched lately, nothing typed): `services/wishmatch_movies/daily.py` (`DailyPicks`), the core's `packages/wishmatch/wishmatch/recent.py` (turns recent titles into a wish), route `GET /api/nl/daily-picks` in `web/routes/nl_picks.py`. Settings `wishmatch.daily_picks` and `wishmatch.recent`. Kept per day in `daily_picks.json` next to the database. Test `tests/test_wishmatch_daily.py`. Home row "Picked for you today" (web, TV, laptop): `static/nl/daily-picks.js` (`NLDaily.homeRow`, started by `home.js` and `tv.js`; styles `*-daily-*` in `nl.css` / `tv.css`). "Get it": `POST /api/nl/daily-picks/download` finds the best copy with `NewEpisodes.pick` (kind "movie", same as films on New & popular) and starts it. Test `tests/test_nl_daily_row.py`.
- **Speed:** model answers kept in `wishmatch_wishes.json` and `wishmatch_wordings.json` next to the database; warm-up at server start (`WishmatchMovies.warm`, status in `GET /api/rec/status`); time it with `utils/time_wishmatch.py <server>`.
- **Taste profiles:** `utils/wishmatch_profiles.py` (made at Train time); read or edit them at `GET/PUT /api/rec/movies/profile/{person}`.
- **Tests:** `packages/wishmatch/tests/` (run by `tests/test_wishmatch_core.py`), `tests/test_wishmatch_movies.py`, `tests/test_wishmatch_crowd.py`, `tests/test_wishmatch_profiles.py`, `tests/test_compare_engines.py`.
- **Remove it:** delete `packages/wishmatch/`, `services/wishmatch_movies/`, the `wishmatch:` section, and set `engine: legacy`.

### Legacy recommender (the fallback)
- **What:** the older rules engine: SQL filters, a quality cut, taste, genre words, vibe search, variety.
- **Files:** `services/recommender_service.py`; rules `recommender_rules.yaml` (loaded by `services/recommender_rules.py`); design notes `docs/RECOMMENDER_ARCHITECTURE.md`.
- **Settings:** funnel sizes and taste formula under `recommender:` in the config; every word list and weight in `recommender_rules.yaml`.
- **Tests:** `tests/test_ratings.py`, `tests/test_recommender_rules.py`, `tests/test_vibe_index.py`.

### Questions pop-up (legacy) and mood map
- **Files:** `services/mood_popup.py` (`MoodSession`), `services/mood_questions.py`, `services/vibe_moods.py` (30 night moods), `services/vibe_popup.py` (film features, session store).
- **Setting:** `recommender.mood_weight`.
- **Tests:** `tests/test_mood_popup.py`, `tests/test_vibe_moods.py`.

### Taste model, vibe index, verdicts
- **Taste model** (off by default): `services/taste_model.py`, `services/taste_runtime.py`, setting `recommender.taste_model.enabled`. Check with `utils/eval_taste_model.py`.
- **Vibe index** (search by feel): built on the Mac by `training/build_vibe_index.py`, served by `services/vibe_index.py`.
- **Verdicts** (rewatch, loved, liked, meh, not for me): `services/verdicts.py`.

## Rating (the Rate tab)

- **What:** rate titles with verdicts and chips, per-season TV verdicts, "this or that" pairs, "Sort out my 7s", search and TMDB import.
- **Files:** routes `web/routes/ratings.py`; `services/verdicts.py`, `services/pairs.py`, `services/catalogue_search.py`; database methods in `database.py` (`rate_item`, `get_rating_queue`...). Front end: `static/app.js`, `templates/index.html`.
- **Tests:** `tests/test_verdicts.py`, `tests/test_pairs.py`, `tests/test_catalogue_search.py`, `tests/test_ratings.py`.

## Watchlist, picks for two, choosing

- **Watch later / watchlist:** `database.py` (`watch_later`), routes `web/routes/watch.py` (original app) and `web/routes/nl_picks.py` (Northern Lights); `static/nl/watch.js`, `watchlist.js`.
- **"For both of us" row:** `services/nl_picks.py`, `static/nl/picks.js`.
- **Choose for us, vetoes, whose turn:** `services/nl_choose.py`, `static/nl/choose.js`. Weekday and time-of-day defaults are `choose_defaults:` in `recommender_rules.yaml`.
- **Watched together, pacts:** `services/nl_together.py`, `static/nl/couple.js`.
- **"How was it?" and spoiler hiding:** `services/nl_reactions.py`.
- **Tests:** `tests/test_watch_later.py`, `tests/test_nl_picks.py`, `tests/test_nl_choose.py`, `tests/test_nl_together.py`, `tests/test_nl_reactions.py`.

## Finding and downloading

- **What:** search Prowlarr, YTS and Apibay; rank the copies; download; file into Jellyfin's folders.
- **Files:** `services/torrent_service.py` (search, download, filing), `services/torrent_ranking.py` ("Best match"), `services/disk_guard.py` (space limits), `services/nl_downloads.py` (states, Retry, restart). Routes `web/routes/torrents.py`, `web/routes/nl_admin.py`.
- **Settings:** `torrent:` (download folder, `max_media_gb`, `min_free_gb`, `leftover_hours` for deleting stopped downloads' partial files, ports), `torrent_ranking:` (quality points, size bands; `best_pick:` decent seeders for the one-tap copy). Prowlarr address and key are env/secrets; Prowlarr must allow the host name in `PROWLARR_URL` (`PROWLARR__SERVER__ALLOWEDHOSTS` in `homelab.yaml`), or it answers HTTP 400 and searches come back empty.
- **Best pick** (the copy one-tap Download takes on New & popular, Today's picks and new episodes by themselves): `best_pick_order()` in `services/torrent_ranking.py`, used by `NewEpisodes.copies()` in `services/nl_new_episodes.py`. Best quality with decent seeders, bigger file first within a quality.
- **Pages:** Get it (below) in the player app; the old Download tab in `static/app.js`; `static/nl/downloads.js` (phone and TV).
- **Shows with the same name** (Scrubs 2001 and the 2026 revival) **and episodes got one by one:** a download is filed on the show it was started for (`media_item_id` passed to `organize_media_files` and `register_source_file`), so every episode lands in one season of one show. Show folders are `Show (Year) [tmdbid-N]` (`_show_folder_name`), so Jellyfin picks the exact TMDB show; a show that already has a folder keeps it. A download from the old Download tab finds its show by name and the year in the release name (`_release_year`, `_find_title_item` in `database.py`). Copies naming another year are dropped, and when an older show has the same name a copy must name the year (`copy_matches`, `NewEpisodes.older_namesake` in `services/nl_new_episodes.py`). At start-up `services/show_year_repair.py` (`ShowYearRepair`, started from `server.py`) fixes files already filed wrong: by folder (`relink_show_files_by_folder` in `database.py`), and by the release name the download remembers (`download_requests`): episodes of a 2026 download filed under the 2001 show are moved on disk to the 2026 show's folder with their subtitles (the show is added from TMDB if missing, `NewEpisodes.show_for_year`), then Jellyfin rescans. Library cards and search say the year after the name when two titles share it (`shared_names`, `with_year` in `services/nl_browse.py`).
- **Which copies count as the title** (player app): `copy_matches` (shows) and `movie_copy_matches` (films) in `services/nl_new_episodes.py`. Apostrophes and colons are dropped before matching and searching (`name_words`, `search_words`), since copy names leave them out ("Philosophers.Stone"). A film with no copy under its main name tries its US/UK names from TMDB (`NewEpisodes.movie_alt_titles`, e.g. "Sorcerer's Stone"). Tests in `tests/test_nl_new_episodes.py`.
- **Tests:** `tests/test_ranking.py`, `tests/test_video_check.py`, `tests/test_disk_guard.py`, `tests/test_download_resume.py`, `tests/test_nl_downloads.py`, `tests/test_show_year_match.py`, `tests/test_organizer.py`.

## Get it (search a title, all seasons on one page, choose a copy)

- **What:** the place to start a download in the player app (web, TV, laptop). Search shows real TMDB titles with their year; you pick one, so files are filed under that title. A show is one page with every season (out, on the server, missing), "Get season", "Choose a copy" (best pick first) and single episodes. "Find a copy" links and TV search results that aren't on the server open it. All on the server; pages only show it. Free (TMDB).
- **Files:** `services/nl_get_it.py` (`GetIt`: search, title page, `get_href`), routes `web/routes/nl_get.py` (`/api/nl/get/search`, `/api/nl/get/{kind}/{tmdb_id}`, `/api/nl/get/item/{id}`). Copies and the download are New & popular's (`/api/nl/new-episodes/copies`, `/download`).
- **Pages:** `/nl/get`, `/nl/tv/get`, `/player/get` (`web/routes/nl_pages.py`; templates `templates/nl/get.html`, `templates/nl/tv/get.html`); drawn by `static/nl/get-it.js` (started by `static/nl/get-web.js` or `tv.js`). Styles `*-get-*` in `nl.css` and `tv.css`.
- **Tests:** `tests/test_nl_get_it.py`.

## New & popular (new episodes and films to download)

Guide: [guides/new-episodes.md](guides/new-episodes.md).
- **What:** new episodes of your shows, popular shows still airing, popular films, and a tab per streaming service (popular shows and films on Netflix, Prime Video...), each with a Download button that starts the best matching copy. Shows start at the next episode in watching order; "Seasons" picks any episode. All on the server; pages only show it.
- **Files:** `services/nl_new_episodes.py` (lists, which episode to offer, matching copies), `web/routes/nl_new.py` (API).
- **Pages:** `/nl/new`, `/nl/tv/new`, `/player/new` (`web/routes/nl_pages.py`, templates `templates/nl/new.html`, `templates/nl/tv/new.html`); drawn by `static/nl/new-episodes.js` (web, TV and laptop; started by `static/nl/new-web.js` or `tv.js`). The "New episodes" row on home is `NLNew.homeRow` in the same file. Styles in `nl.css` and `tv.css` (`*-new-*`). Downloads start through `start_download()` in `web/routes/torrents.py`, same as the Download tab.
- **Settings:** `new_episodes:` in `config.yaml`. The service tabs are `providers`, their country is `watch_region` (set yours in `config.local.yaml`). Needs the TMDB key (free).
- **Tests:** `tests/test_nl_new_episodes.py`.
- **By themselves:** `services/nl_auto_episodes.py` keeps the next episodes of the shows you watch ready, one at a time in order (job `start_auto_episodes` in `server.py`, `auto_episodes_once` in `web/routes/nl_new.py`, last run at `GET /api/nl/auto-episodes`). Settings `auto_episodes:` in `config.yaml` (off) and `homelab/config.yaml` (on in prod). Tests `tests/test_nl_auto_episodes.py`.

## Library and browsing (Northern Lights)

- **What:** home rows, Movies and Shows, title and show pages, search, next episode, recently added, hide from home, cast and trailer.
- **Files:** `services/nl_browse.py`, `services/nl_polish_b.py`; routes `web/routes/nl_library.py`, pages `web/routes/nl_pages.py`; front end `static/nl/home.js`, `browse.js`, `title.js`, `show.js`, `polish.js`, `nl.js`; templates `templates/nl/`.
- **Search** (web top bar, TV Search page): `NLBrowse.search` in `services/nl_browse.py` over `services/catalogue_search.py`. Season words ("scrubs season 2", "s2", "2x05") are split off by `split_season` and the show opens on that season (`?season=N`, read by `static/nl/show.js` and the TV show page in `static/nl/tv/tv.js`). No exact match: the nearest spellings from `CatalogueSearch.close_ids` (RapidFuzz; `CLOSE_MIN` is how close is close enough), shown under "No exact match. Closest titles:". Get it uses the same two (`GetIt.search`). Tests `tests/test_catalogue_search.py`, `tests/test_nl_browse.py`, `tests/test_nl_get_it.py`.
- **Tests:** `tests/test_nl_browse.py`, `tests/test_nl_polish_b.py`, `tests/test_nl_next.py`.

## Playback

Guide: [guides/playback.md](guides/playback.md).
- **What:** decide how to play a file on each screen (original file or converted copy), audio and subtitle choice, resume, progress for each viewer.
- **Server files:** `services/jellyfin_playback.py` (asks Jellyfin, `stream_for()`; track names in `audio_label()`, `subtitle_label()` and `_name_duplicates()`), `services/device_profiles.py` (what each screen can play: browser, laptop, TV, cast), `services/nl_track_memory.py` (remembered audio/subtitles; the first pick otherwise is `pick_subtitle_track()` in `services/nl_people.py`), `services/nl_player_extras.py` (thumbnails, chapters, skip intro), `services/nl_picture.py`. Routes `web/routes/nl_play.py` (also the `/nl/jf/` proxy: a strict allowlist, never widen it without a test).
- **Page files:** `static/nl/player-core.js` (the only file that touches the video element or the TV bridge; `fetchSubtitle()` gets a subtitle file itself so the film never waits for it, times in `SUB_NOTE_MS`, `SUB_RETRY_MS`, `SUB_GIVE_UP_MS`), `player.js` (controls; the subtitle Delay row and its + / − hint are `formatDelay()`, `delayMeaning()` and `DELAY_HINT`), `player-extras.js`, `subtitles.js`, `cast.js`; `templates/nl/player.html`.
- **Settings:** per-person quality cap and skip length (me page). Laptop profile bitrate is in `device_profiles.py`.
- **Tests:** `tests/test_nl_playback.py`, `tests/test_nl_player_api.py`, `tests/test_nl_device_profile.py`, `tests/test_nl_laptop*.py`, `tests/test_nl_subtitles.py`, `tests/test_nl_track_memory.py`, `tests/test_nl_player_extras.py`, `tests/js/`.

## TV app

Guide: [guides/tv-app.md](guides/tv-app.md).
- **What:** an Android TV app. It shows the server's TV pages (`/nl/tv/`) in a WebView and plays video in Media3 behind them.
- **Files** (`tv-app/app/src/main/java/app/northernlights/tv/`): `MainActivity.kt` (the WebView), `NativeBridge.kt` (`window.NorthernLightsNative`, the calls the page can make), `PlayerController.kt` (Media3 player), `PlaybackLogic.kt` (buffers: `bufferPlan()` sizes the skip-back memory from free memory and the file's bitrate; track picking; `subtitleLift()` is how high Normal / Raised / High put the subtitles), `NlRenderersFactory.kt` and `AudioDownmix.kt` (sound), `SubtitleLook.kt` (subtitle size/position/delay), `VideoSupport.kt` (Dolby Vision 7), `PlaybackCache.kt`, `ServerConfig.kt` + `SettingsActivity.kt` (server address), `UpdateCheck.kt` + `AppUpdater.kt` (self-update).
- **TV pages:** `templates/nl/tv/`, `static/nl/tv/tv.js`, `focus.js` (remote D-pad focus), `tv.css` (the aurora look).
- **Build:** `.github/workflows/tv-app.yml` builds the APK on every push and publishes `main` builds to the `tv-app` pre-release, which the TV checks for updates. Its address is `BASE` in `UpdateCheck.kt` (change it if you fork the repo).
- **Tests:** `tv-app/app/src/test/` (JUnit, run by CI), `tests/test_nl_tv.py`.

## Laptop player (/player)

- Reuses the TV pages with laptop controls. Pages in `web/routes/nl_pages.py` (`/player/...`); laptop profile in `services/device_profiles.py`; the laptop's stream is Jellyfin's `main.m3u8`, never the master list with its h264 SDR choice (`original_picture_playlist` in `services/jellyfin_playback.py`). The "converting" note (none for a repackage, "Original picture. Only the ... sound is converted" for sound only) is `describe_conversion()` in `services/nl_picture.py`. Tests: `tests/test_nl_laptop.py`, `tests/test_nl_laptop_quality.py`, `tests/test_nl_settings.py` (notes).

## Save for offline (watch without the server)

Guide: [guides/playback.md](guides/playback.md#save-for-offline-trips).
- **What:** a "Save for offline" button on title and show pages (phone and laptop web pages, laptop player; not the TV). It downloads the original file (no conversion) and its subtitle files to the device, named "Title (Year).mkv" / "Show - S01E02.mkv" with matching subtitle names, to play later in VLC or IINA. A show saves the season on screen. Nothing changes on the server. Free.
- **Files:** `services/nl_offline.py` (`OfflineCopies`: what can be saved, file names, folder check), routes in `web/routes/nl_library.py` (`GET /api/nl/offline/{id}`, `/api/nl/offline/file/{source_id}`, `/api/nl/offline/subtitle/{source_id}/{n}`), page `static/nl/offline.js` (panel, "Save all"; started by `title.js`, `show.js`, `static/nl/tv/tv.js` on `/player` only), styles `nlo-*` in `static/nl/delete.css`.
- **Tests:** `tests/test_nl_offline.py`.

## Fix subtitle timing (on mars)

Guide: [guides/playback.md](guides/playback.md).
- **What:** "Fix timing…" in the player's Subtitle settings, for a subtitle file next to the video (a downloaded one). The person picks how much mars listens to (first 10 or 20 minutes, or all of it), each with a time estimate. Mars copies that stretch of sound (ffmpeg, reading no faster than a cap so a playing film keeps its disk room), lines the subtitle up with the voices (ffsubsync), checks the share of line time with talking under it before and after, and keeps the fix only if it went up. The film keeps playing; the fixed file comes in when done and the Delay goes back to 0. "Undo timing fix" brings the original back. One fix at a time. Free.
- **Files:** `services/nl_subtitle_sync.py` (`SubtitleSync`: options and estimates, the background job, backup, undo, `annotate()` marks tracks `fixable`/`fixed` and puts the file's version on its URL; `Tools`: ffmpeg, ffsubsync, `speech_match()`), routes in `web/routes/nl_play.py` (`GET`/`POST /api/nl/subtitle-fix/{source_id}`, `GET /api/nl/subtitle-fix/job/{id}`, `POST /api/nl/subtitle-fix/{source_id}/undo`), the track's file name in `extract_tracks()` (`services/jellyfin_playback.py`), page part in `static/nl/player.js` (`fixTimingItems()`, `openFixTiming()`, `followFix()`, `reloadSubtitleFile()`). ffmpeg is installed in the `Dockerfile`; ffsubsync is in `pyproject.toml`. Backups: `<data>/subtitle-sync/backups/<source id>/`.
- **Settings:** `subtitle_sync:` in `config.yaml` / `homelab/config.yaml` (listening choices, disk speed, read cap, work time).
- **Tests:** `tests/test_nl_subtitle_sync.py` (the last part runs real ffmpeg and ffsubsync on a made-up film when they are installed).
- **Word way:** when mars already has the words of a film (from Automatic subtitles below), or can make them, Fix timing first matches each line to the words heard (`_by_words()`), and falls back to ffsubsync only when too few lines match.

## Automatic subtitles (on mars)

Guide: [guides/playback.md](guides/playback.md).
- **What:** after a film or episode lands, with no English subtitle inside it or next to it, mars on its own (1) writes down what is said with Whisper (free, runs on mars; translates to English when the sound is in another language) and saves it as the "English · AI subtitles" track; (2) downloads a subtitle through Jellyfin's OpenSubtitles and lines each line up with the words heard, saved as "English · AI-timed" when enough lines matched. New items go first; older ones a few each night. One at a time, at low priority, while you keep watching. The player shows "Mars is making subtitles for this (N left)" when the film starts and switches the new track on by itself when done.
- **Files:** `services/nl_auto_subtitles.py` (`AutoSubtitles`: what needs it, queue, night backlog, status, the job), `services/nl_transcribe.py` (Whisper in its own low-priority process), `services/nl_subtitle_words.py` (word matching `align()`, AI file names, languages, `.srt` writing), wiring in `web/state.py` and `server.py` (`start_auto_subtitles`), route `GET /api/nl/auto-subtitles/{source_id}` and `auto_subtitles` in the play answer (`web/routes/nl_play.py`), labels in `extract_tracks()` (`services/jellyfin_playback.py`), ranking in `pick_subtitle_track()` (built-in, then AI-timed, then AI subtitles, then other downloads), page part `watchAutoSubtitles()` / `autoSubtitlesReady()` in `static/nl/player.js`. faster-whisper is in `pyproject.toml`; the model downloads once to `<data>/whisper-models`. Done markers and words: `<data>/subtitle-sync/auto/`. The app's memory limit is 3g in `homelab.yaml`.
- **Settings:** `auto_subtitles:` in `config.yaml` (off) / `homelab/config.yaml` (on, prod only): model, threads, night hours, backlog per night, `first` (older titles done before the rest: New Girl, Scrubs), minimum matched share.
- **Tests:** `tests/test_nl_auto_subtitles.py`.

## Casting and the phone keyboard

- **Chromecast:** `services/nl_cast.py` (signed stream links), `static/nl/cast.js` (sender), `cast-receiver.js` (receiver). Setting `northern_lights.cast_base_url`. Notes: `docs/casting.md`.
- **Type on the phone for TV search:** `services/nl_type.py`, `web/routes/nl_type.py`, `static/nl/type.js`, `static/nl/tv/phone-keyboard.js`, `static/nl/qr.js`.
- **Tests:** `tests/test_nl_cast.py`, `tests/test_nl_type.py`.

## Jellyfin

- **What:** Jellyfin holds the files' playback. The app creates and repairs the Movies and Shows libraries and asks it for streams.
- **Files:** `services/jellyfin_service.py` (libraries), `services/jellyfin_playback.py` (streams, progress). Settings `jellyfin_library:`; address and key from env/secrets.
- **Tests:** `tests/test_nl_playback.py`, `tests/nl_fake.py` (a fake Jellyfin the tests use).

## Watched cleanup

- **What:** once a day, deletes a film or episode watched over N days ago: by everyone (`watched_by: all`) or by either of you (`watched_by: any`, mars). Shows go whole (`shows: whole_show`): a show's episodes only go once every episode of it on the server is watched (`whole_shows` in the same file); `shows: each_episode` deletes them one by one. Keeps favourites, anything part way through and anything on a watchlist. `dry_run: true` only lists. The admin page (`/nl/admin`, `static/nl/admin.js`) shows the last run and why the other watched titles were kept (`KEPT_REASONS` in the same file).
- **Files:** `services/media_cleanup.py`. Setting `media_cleanup:` in `homelab/config.yaml` (`watched_by`, `days_after_watched`, `dry_run`, `shows`).
- **Tests:** `tests/test_media_cleanup.py`.

## IMDb and Rotten Tomatoes scores

- **What:** once a day on mars prod, finds each title's IMDb number (TMDB, free) and asks OMDb (omdbapi.com, free key: 1,000 lookups a day) for its IMDb score, Rotten Tomatoes critics score and Metacritic score. Best-known films first. Wishmatch's quality and rating filter use them (`title_quality` in `services/wishmatch_movies/adapter.py`, `quality_source`, `rt_weight`, `default_min_rating` in `recommender_rules.yaml`); the cards will show them (`docs/WISHMATCH_NEXT.md`).
- **Files:** `services/title_scores.py` (`TitleScores`), started in `server.py` (`start_title_scores`); by hand `utils/fetch_title_scores.py` (`--status` shows progress). Columns `media_items.imdb_id`, `imdb_rating`, `imdb_votes`, `rt_score`, `metacritic`, `scores_checked_at`; daily counts in `title_scores_days` (schema v24).
- **Settings:** `title_scores:` in `config.yaml` (off) and `homelab/config.yaml` (on, `run_in: [prod]`, `omdb_per_day: 1000`). Key: Homelab secret `OMDB_API_KEY`.
- **On cards:** IMDb and Rotten Tomatoes first, TMDB only until IMDb is known, our own score as a small "ours" note: `scoreMeta` in `static/app.js` (original app), `scoreFacts` in `static/nl/nl.js` (web and TV title pages, from the title API's `scores`, made by `card_scores` in `services/title_scores.py`).
- **Tests:** `tests/test_title_scores.py`, `tests/test_card_scores.py` (+ `tests/js/card_scores_check.js`).

## Delete from server

- **What:** a "Delete from server" button on the title and show pages (web and TV) deletes a movie, one season or a whole show for everyone. A panel first shows what goes and how much space it frees; "Keep it" is the first focus. Ratings and watch history stay.
- **Files:** `services/nl_delete.py` (`LibraryDelete`), routes `GET/POST /api/nl/delete/{id}` in `web/routes/nl_library.py`, panel `static/nl/delete.js` + `static/nl/delete.css` (loaded by both base templates), buttons in `static/nl/title.js`, `static/nl/show.js`, `static/nl/tv/tv.js`. File rules shared with the watched cleanup (`related_files`, `delete_files` in `services/media_cleanup.py`).
- **Tests:** `tests/test_nl_delete.py`.

## Status and admin

- **Header status, admin page:** `services/nl_health.py`, `web/routes/nl_admin.py`, `static/nl/health.js`, `admin.js`. Tool links: `northern_lights.tools`.
- **Admin API for the Mac** (`/admin/*`, needs `ADMIN_TOKEN`): `services/admin_api.py`, `services/model_bundle.py` (install, rollback), `services/catalogue_patch.py`.
- **Version and logs:** `services/app_version.py`; JSON logs from `homelab.logs` in `server.py`.
- **Tests:** `tests/test_nl_health.py`, `tests/test_admin_api.py`, `tests/test_healthz.py`, `tests/test_app_version.py`.

## Deployment (mars)

Guide: [guides/deployment.md](guides/deployment.md).
- **Files:** `homelab.yaml` (how Homelab runs it), `homelab/config.yaml` (its settings), `Dockerfile`, `.github/workflows/ci.yml` (checks, then builds the image on `main`).
- **Flow:** merge to `main` -> CI builds `ghcr.io/rupaai/smart-recommender-player:sha-...` -> Homelab puts it on dev -> you press Promote for prod. Never deploy by hand.
- **Secrets:** set in the Homelab companion; they arrive as files and `services/homelab_secrets.py` reads them.
- **Tests:** `tests/test_layout.py` (the image copies every folder the server needs), `tests/test_homelab_secrets.py`, `tests/test_homelab_logs.py`, `tests/test_homelab_ports.py` (Prowlarr publishes no port and allows the `prowlarr` host name).

## Training and tagging (Mac)

Guide: [guides/training.md](guides/training.md).
- **Train button:** `ops/mac/install.sh` adds it; `ops/mac/train-now.sh` -> `ops/mac/nightly.sh`: backup, weekly catalogue refresh, snapshot, vibe index, MovieLens crowd, mood tags for new titles, taste profiles, check, publish.
- **Files:** `ops/mac/cc.py` (talks to `/admin`), `ops/mac/pipeline.py` (settings, check), `training/`, `utils/build_full_catalogue.py`, `utils/backfill_*.py`, `utils/mood_tag_ollama.py` (free tags with Gemma), `utils/mood_tag.py` (paid Haiku tags; ask first), `utils/wishmatch_profiles.py`.
- **Settings:** `nightly:` in `config.yaml`; `wishmatch.tagging_model`; `~/.couchcinema/env` on the Mac (server address and admin token).
- **Tests:** `tests/mac/test_nightly.sh`, `tests/test_pipeline.py`, `tests/test_mac_client.py`, `tests/test_mood_tag_ollama.py`.

## Database

- **File:** `database.py` (`DatabaseManager`). One SQLite file, `catalogue_full.db` (`DATABASE_PATH` overrides). `catalogue.db` is a small test copy.
- **Add a column or table:** add a new `_migrate_vNN_*` method (additive, safe to run twice) and call it in order at the top; bump `PRAGMA user_version`.
- **Try changes on a copy:** `DATABASE_PATH=/tmp/copy.db uv run python server.py`.

## Looks

- Original app: `static/styles.css` (the light "ticket" look). Phone pages: `static/nl/nl.css`. TV, laptop and player: `static/nl/tv/tv.css`, `static/nl/player.css` (the soft aurora look). Fonts in `static/fonts/`.

## "I want to..." quick list

| I want to... | Edit |
|---|---|
| add or rename a person | `northern_lights.people` in `config.local.yaml` / `homelab/config.yaml` |
| switch recommender | `recommender.engine` (`wishmatch` or `legacy`) |
| make a typed word work in Wishmatch | `wishmatch.lexicon` or `wishmatch.genre_hints` in `recommender_rules.yaml` |
| change films vs shows share | `wishmatch.mix` in `recommender_rules.yaml` |
| change how far back today's picks look | `wishmatch.daily_picks.days` in `recommender_rules.yaml` |
| make picks better known / more obscure | `wishmatch.candidates.known` and `min_popularity` |
| wait less for the wish reader | `wishmatch.wish_reader.wait_seconds` |
| load the model at server start / word questions ahead | `wishmatch.wish_reader.warm_at_start`, `wishmatch.questions.preword_at_start` |
| change the disk cap | `torrent.max_media_gb` in `homelab/config.yaml` |
| change when stopped downloads' partial files are deleted | `torrent.leftover_hours` in `homelab/config.yaml` (0 = keep) |
| delete a film or show by hand | "Delete from server" on its page (web or TV) |
| save a film or season to watch without the server (travel) | "Save for offline" on its page (phone, laptop or `/player`) |
| let poorly rated titles into Wishmatch by default | `wishmatch.default_min_rating` (IMDb score; the "Any rating" chip does it per search) |
| weigh Rotten Tomatoes more or less | `wishmatch.rt_weight` |
| change how many OMDb lookups a day | `title_scores.omdb_per_day` in `homelab/config.yaml` (free key: 1,000) |
| turn real watched cleanup on or off | `media_cleanup.dry_run` in `homelab/config.yaml` |
| clean up what only one of us watched | `media_cleanup.watched_by: any` (`all` = both of us) |
| delete a show's episodes one by one instead of once the whole show is watched | `media_cleanup.shows: each_episode` (`whole_show` = default) |
| change "Best match" download ranking | `torrent_ranking:` in the config |
| change how many seeders the one-tap "best pick" copy needs | `torrent_ranking.best_pick` (`min_seeders`, `per_gb`) in the config |
| change which copies count as "may stutter on the TV" | `torrent_ranking.hard_to_play` (`words`, `words_4k`, `multiplier`) in the config |
| change which new episodes and popular shows are listed | `new_episodes:` in `config.yaml` |
| keep more or fewer episodes ready, or stop auto-downloading episodes | `auto_episodes.episodes_ahead` / `enabled` in `homelab/config.yaml` |
| change the streaming-service tabs or their country | `new_episodes.providers` and `watch_region` (country in `config.local.yaml`) |
| let "Fix timing" listen longer or shorter, or read the disk faster | `subtitle_sync.choices_minutes`, `max_read_mb_per_second` in `homelab/config.yaml` |
| turn automatic subtitles off, or change how many old titles get them each night | `auto_subtitles.enabled`, `backlog_per_night`, `night_hours`, `first` (which old titles go first) in `homelab/config.yaml` |
| change the TV look | `static/nl/tv/tv.css` |
| change the player controls | `static/nl/player.js` (logic in `player-extras.js`) |
| change which files play untouched on the TV | `TV_PROFILE` in `services/device_profiles.py` |
| add a page or address | a route in the right `web/routes/*.py` file (see `web/README.md`) |
| add a database column | a new `_migrate_vNN_*` in `database.py` |
