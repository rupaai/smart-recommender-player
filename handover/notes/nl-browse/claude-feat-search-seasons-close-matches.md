---
feature: nl-browse
status: ready
---
## Line
- **M2 Browse** (merged): `nl_browse.py`, home with Continue Watching, Movies, Shows, title and show pages, search, next-episode card and per-show autoplay. Titles whose files are gone are hidden. Search reads season words ("scrubs season 2", "s2", "2x05", "series 3"; `split_season` in `services/catalogue_search.py`) and opens the show on that season (`?season=N`); when nothing matches, it shows the nearest spellings ("scurbs" finds Scrubs; `close_ids`, RapidFuzz string distance, no model, free) under "No exact match. Closest titles:". Get it does the same: season words are left out of the TMDB search, and the catalogue's nearest title is searched when TMDB finds nothing (Labiba 2026-12-16: "i had a hard time finding scrubs seasons").

## What changed
Search finds a show from "name season N" and from small typos, on web, TV and Get it.
