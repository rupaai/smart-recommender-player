---
feature: search-download
status: ready
---
## Line
- **A. Search and download** (`torrent_service.py`): providers Prowlarr (optional, `PROWLARR_URL`/`PROWLARR_API_KEY`) then YTS then Apibay. Downloads run as asyncio tasks tracked in the in-memory `downloads_store`; finished files are organised into Jellyfin's layout (`Movie (Year)/…`, `Show (Year) [tmdbid-N]/Season XX/Show - SxxEyy`; a show that already has a plain folder keeps it) and registered in `media_sources` on the item the download was started for, so episodes got one by one stay in one season of one show. Same-named shows (Scrubs 2001 vs the 2026 revival, Labiba 2026-12-11): the year in the release name picks the show, copies naming another year are dropped, a copy must name the year when an older show has the name, the library labels such titles with their year, and at start-up `services/show_year_repair.py` fixes files filed wrong before (by folder, and by the remembered download's release name: moves the episode files to the right show's folder and adds that show from TMDB if missing). Healthy Prowlarr indexers: YTS, ThePirateBay, NyaaSi, Knaben (EZTV unreachable; 1337x and friends need FlareSolverr, left out). Disk guard: `torrent.max_media_gb`, `torrent.min_free_gb`. A VobSub picture subtitle (`.sub`) moves with its `.idx` under the same new name.

## Open work
- **Same-named shows:** confirmed on mars by Labiba (2026-12-11): Scrubs revival now shows as its own show with season 1 and season 2. Season 10/11 numbering would also be fine with her. Only the last 200 downloads are remembered, so an older misfiled episode must be deleted and got again from Get it.

## What changed
Existing misfiled Scrubs (2026) episodes are moved back by the download's release name; same-named titles get the year in the library.
