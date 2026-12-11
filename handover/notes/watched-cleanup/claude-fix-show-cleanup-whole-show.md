---
feature: watched-cleanup
status: ready
---
## Line
- **Watched cleanup** (`services/media_cleanup.py`, `media_cleanup:` in `homelab/config.yaml`): once a day, deletes a movie watched more than 7 days ago, by either person on mars (`watched_by: any`; `all` = everyone). Shows go whole (`shows: whole_show`, Labiba 2026-12-01: not episode by episode): a show's episodes are deleted only once every episode of it on the server passes the rules; `each_episode` = one by one. Keeps favourites (title or show, anyone's), anything someone is part way through, and anything on someone's watchlist (shared or "Just me"). Only under Movies and Shows; subtitles and empty folders go too. Real deletes on mars since 2026-11-02 (`dry_run: false`); the report counts why each other watched item stayed. Media cap on `mars`: `torrent.max_media_gb: 500`.

## What changed
Shows are no longer cleaned up episode by episode: the whole show goes once all its episodes on the server are watched.
