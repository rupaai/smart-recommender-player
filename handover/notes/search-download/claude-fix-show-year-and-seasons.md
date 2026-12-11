---
feature: search-download
status: ready
---
## Line
- **A. Search and download** (`torrent_service.py`): providers Prowlarr (optional, `PROWLARR_URL`/`PROWLARR_API_KEY`) then YTS then Apibay. Downloads run as asyncio tasks tracked in the in-memory `downloads_store`; finished files are organised into Jellyfin's layout (`Movie (Year)/…`, `Show (Year) [tmdbid-N]/Season XX/Show - SxxEyy`; a show that already has a plain folder keeps it) and registered in `media_sources` on the item the download was started for, so episodes got one by one stay in one season of one show. Same-named shows (Scrubs 2001 vs the 2026 revival, Labiba 2026-12-11): the year in the release name picks the show for old Download tab downloads, copies naming another year are dropped, a copy must name the year when an older show has the name, and start-up moves misfiled episodes back by their folder (`relink_show_files_by_folder`). Healthy Prowlarr indexers: YTS, ThePirateBay, NyaaSi, Knaben (EZTV unreachable; 1337x and friends need FlareSolverr, left out). Disk guard: `torrent.max_media_gb`, `torrent.min_free_gb`. A VobSub picture subtitle (`.sub`) moves with its `.idx` under the same new name.

## Open work
- **Same-named shows, next:** after deploy, check on mars that Scrubs (2026) episodes show the 2026 details. Episodes from the old Download tab that went into the "Scrubs (2001)" folder can't be told apart by folder; delete and get them again from Get it.

## What changed
Year-aware show matching and one-show filing for single episodes (Scrubs 2026 showed Scrubs 2001's details).
