---
feature: nl-laptop
status: ready
---
## Line
- **Laptop app at /player** (built): pages at `/player` reuse the TV templates, with laptop controls and original quality: a laptop profile (400 Mbps) sends the video untouched or only repackaged, the audio is converted only when needed (FLAC or AAC stereo), and anything that would re-encode the video, including picture subtitles, asks first with "Play a converted copy (lower quality)". Dolby Vision with a base layer (profile 7 `DOVIWithEL`, 8.x) is listed in the laptop's HEVC range types so Jellyfin 10.11 copies it; profile 5 (`DOVI`) still converts. The laptop gets Jellyfin's `main.m3u8` (the copied stream), not `master.m3u8`: for HDR films the master list also offers an h264 SDR re-encode, which hls.js picks on a non-HDR screen (`original_picture_playlist`). Jellyfin calls every HLS stream "Transcode", so `describe_conversion` judges by the reasons: container only = no note, container + sound only = state `sound` (Picture menu only, no pop-up). VP9 films (e.g. The Matrix) still ask for a converted copy. The film never waits for a subtitle: the page fetches the file itself and adds it when it arrives (`fetchSubtitle` in `player-core.js`), because a browser holds a video back while a shown subtitle loads and hls.js then nudges it every 2 s.

## What changed
Harry Potter seemed to rewind every 2 seconds on the laptop (Labiba, 2026-12-30): Jellyfin needed 3 minutes to pull the subtitles out of a 10 GB file. The film now starts at once and the subtitles appear when ready.
