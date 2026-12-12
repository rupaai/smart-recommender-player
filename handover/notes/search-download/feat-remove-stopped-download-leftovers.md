---
feature: search-download
status: ready
---
## Line
- **A. Search and download** (`torrent_service.py`): providers Prowlarr (optional, `PROWLARR_URL`/`PROWLARR_API_KEY`) then YTS then Apibay. Downloads run as asyncio tasks tracked in the in-memory `downloads_store`; finished files are organised into Jellyfin's layout (`Movie (Year)/…`, `Show (Year) [tmdbid-N]/Season XX/Show - SxxEyy`; a show that already has a plain folder keeps it) and registered in `media_sources` on the item the download was started for, so episodes got one by one stay in one season of one show. Same-named shows (Scrubs 2001 vs the 2026 revival, Labiba 2026-12-11): the year in the release name picks the show, copies naming another year are dropped, a copy must name the year when an older show has the name, the library labels such titles with their year, and at start-up `services/show_year_repair.py` fixes files filed wrong before (by folder, and by the remembered download's release name: moves the episode files to the right show's folder and adds that show from TMDB if missing). Healthy Prowlarr indexers: YTS, ThePirateBay, NyaaSi, Knaben (EZTV unreachable; 1337x and friends need FlareSolverr, left out). Disk guard (`services/disk_guard.py`): `torrent.max_media_gb` (500 GB on mars, counts Movies + Shows + downloads, not the whole disk) and `torrent.min_free_gb`; files count by the space they really take, since the downloader makes a file at its final size at once (2026-12-12: unfinished downloads used to count twice), and the refusal says which limit was hit. Partial files of a stopped, failed or refused download are deleted once untouched for `torrent.leftover_hours` (6; checked hourly in `server.py`, running downloads kept; Labiba 2026-12-12: "removed after few hours of cancellation"). A VobSub picture subtitle (`.sub`) moves with its `.idx` under the same new name.

## Open work
- **Same-named shows, next:** after deploy, check the start-up log line "[Library] Show repair" on mars and that Scrubs (2026) shows its own details. Only the last 200 downloads are remembered, so an older misfiled episode can't be told apart: delete it and get it again from Get it.

## What changed
Stopped downloads' leftover files are removed after 6 hours, so they stop counting against the media limit.
