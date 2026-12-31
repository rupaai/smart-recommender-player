# Playback: how a film gets to the screen

The goal: play big films (an 80 GB "remux", a straight copy of a Blu-ray) at **original
quality, with no conversion**, on the TV.

Two words first:
- **Original file** (also "direct play"): the screen gets the file exactly as it is on disk.
  Best picture and sound, almost no work for the server.
- **Converted copy** (also "transcoding"): Jellyfin re-encodes the video or sound on the fly
  into something the screen can play. Lower quality, and heavy for the server's processor.

## What happens when you press Play

```mermaid
sequenceDiagram
  participant S as Screen (TV / browser)
  participant A as Northern Lights server
  participant J as Jellyfin
  S->>A: /api/nl/play/{id} (who is watching, which screen)
  A->>J: Can this screen play the file? (its "device profile")
  J-->>A: yes, original file / no, needs conversion (and why)
  A-->>S: stream address, audio and subtitle tracks, where to resume
  S->>A: video through /nl/jf/... (the app passes Jellyfin's stream on)
  S->>A: progress every few seconds (saved for each viewer; at the end or 90% it is marked watched)
```

- The **device profile** (`services/device_profiles.py`) lists what each kind of screen can
  play: video and audio formats, top bitrate. There are profiles for the browser (built from
  what the browser says it supports), the laptop (up to 400 Mbps), the TV (up to 400 Mbps,
  every lossless audio format) and the Chromecast.
- The screen never sees Jellyfin's key, user ids or file paths. Everything goes through the
  app, and `/nl/jf/` only lets through video, subtitles, thumbnails and artwork.

## On the TV: always the original

The TV app asks for the original file every time. The TV's own player (Media3, Google's
Android video player) plays it, with the extra pieces needed for remuxes:

- **Sound:** Dolby TrueHD, DTS-HD and other lossless formats are decoded on the TV by an
  FFmpeg add-on, or passed untouched to a sound system that takes them. On TV speakers,
  surround is mixed down to stereo with the dialogue kept clear.
- **Picture:** Dolby Vision profile 7 (common on UHD Blu-ray remuxes) plays as its HDR10 base
  layer. The TV switches its refresh rate to match the film (24 fps films play at 24 Hz).
- **Subtitles inside the file** (text, or disc pictures like PGS) are drawn by the TV app
  from the file it is already playing, so Jellyfin doesn't have to read the whole 80 GB file
  to pull them out. Size, background, position and delay settings work on all of them.
- **Subtitle delay:** Subtitles, then Subtitle settings, then Delay. Words show before you hear
  them? Press + (each line comes later). Words come after the voice? Press − (lines come sooner).
  Each press is 0.25 s. The row says which way it is set ("words later"), and a hint under it
  repeats the rule. The delay belongs to one file and starts at 0 for the next one.
- **Which subtitle starts:** with subtitles on, a subtitle inside the video beats a downloaded file in the
  same language (the one inside was made for this copy; a downloaded one may be for another cut). A subtitle
  inside the video with no language label counts as your language when all the video's sound is in it.
  What you picked for a title last time still wins (`pick_subtitle_track()` in `services/nl_people.py`).
- **Fix timing (a downloaded subtitle that is off):** Subtitles, then Subtitle settings, then
  Fix timing. Pick how much mars listens to: the first 10 or 20 minutes, or the whole film. Each
  choice says about how long it takes (mostly reading the film from the disk: an episode is under
  a minute, 20 minutes of an 80 GB remux about 12 minutes). Keep watching; when mars is done the
  fixed subtitle comes in by itself and Delay goes back to 0. How it works: mars marks when people
  talk in the sound and when lines show in the subtitle, slides one over the other to where they
  overlap most (also trying the usual speed differences between film versions), then checks how
  much of the line time has talking under it before and after. It keeps the fix only if that went
  up, and the message shows both numbers. "Undo timing fix" puts the original back. While a film
  plays, the fix reads the disk at most 20 MB/s (`subtitle_sync.max_read_mb_per_second`) so the
  film keeps enough room. Subtitles inside the film can't be fixed here (they are already in time).
  When mars already has the film's words (see below), it matches each line to the words instead.
- **Automatic subtitles (no English subtitle at all):** after a film or episode shows up in the
  library, mars checks for an English subtitle. If there is none, on its own it:
  1. listens to the whole soundtrack with Whisper (a free speech-to-text program on mars) and writes
     down every word with the second it was said. Foreign films are translated into English. This
     is the **"English · AI subtitles"** track: right timing, rougher wording.
  2. downloads a subtitle from OpenSubtitles and lines it up word by word: a run of two or more
     matching words moves a line to where those words were said; lines between matches keep their
     spacing; lines that match nowhere (a scene this copy doesn't have) are dropped. If at least 40%
     of lines matched, it saves **"English · AI-timed"**: good wording, this copy's timing.
  You can watch while it works. When you start the film, a note says how long is left; when it is
  done, another says so and the new track switches on (on the TV the stream restarts at the same
  spot). Newly added items go first; older ones a few per night, starting with the titles in
  `auto_subtitles.first` (New Girl, then Scrubs, episodes in order) (`auto_subtitles:` in
  `homelab/config.yaml`). Subtitle order when you turn subtitles on: inside the video, AI-timed,
  AI subtitles, other downloads.
- **Buffering:** the TV keeps about 15 seconds ahead in memory for a 92 Mbps remux (the TV
  has only 1.8 GB of memory). The home Wi-Fi measured 294 Mbps, plenty for that.
- **Skip back:** the TV also keeps what was just played in memory, as much as its free memory
  allows when the film starts: about 10 seconds of a 92 Mbps remux, up to a minute of a lighter
  film (`bufferPlan()` in `PlaybackLogic.kt`, sized by the file's bitrate). A skip back inside
  that is instant; further back has to load again. Playback info shows it as "Kept for skip back".

If Jellyfin says the TV can't take the original (rare), the player says why and offers
**Play a converted copy (lower quality)**. It never converts without asking.

## In a browser or on a laptop

- **Laptop** (`/player/`): sends the video untouched or only repackaged; converts the sound
  only when the browser can't play it (to FLAC or stereo AAC). Anything that would re-encode
  the video asks first. When only the sound is converted there is no pop-up; the Picture menu says
  "Original picture. Only the TrueHD sound is converted..." (`describe_conversion` in `services/nl_picture.py`).
  The laptop is given Jellyfin's `main.m3u8` (the copied stream) rather than `master.m3u8`: for HDR films the
  master list also offers an h264 SDR re-encode, which the browser picks on a screen that isn't HDR
  (`original_picture_playlist` in `services/jellyfin_playback.py`).
- **Phone / browser** (`/nl/`): may convert, within the quality cap set on the me page.
- **Chromecast:** gets a signed, short-lived link to the stream.

## Save for offline (trips)

For when streaming from the server would be slow, like abroad. On a film or show page (phone,
laptop, or the laptop player `/player`), press **Save for offline**. The panel lists what it saves:

- the **original file**, untouched (same quality as at home; a remux can be 80 GB, so the panel says
  the total and warns when it is big), and
- the **subtitle files** next to it. Subtitles inside the video file come along anyway.

Each file is its own download; **Save all** starts them one after another (the browser may ask to
allow several downloads). A show saves the season on screen. Files are named "Title (Year).mkv" or
"Show - S01E02.mkv", and subtitles get the same name plus their language ("Title (Year).en.srt"), so
the player picks them up.

Play them in **VLC** (free, Mac, iPhone, Android) or **IINA** (free, Mac). A browser can't play most
MKV files by itself. Download at home before you go: away from home the server is only reachable
over Tailscale, and the home internet's upload speed sets how fast it goes. A broken download can
continue where it stopped (the server answers range requests).

Only files the catalogue knows, inside the Movies and Shows folders, are ever sent
(`services/nl_offline.py`, same folder rule as "Delete from server"). Watching offline is not
reported back, so mark it watched in the app when you're home.

## Audio and subtitle choice

- Each person sets preferred audio and subtitle languages and the subtitle look (me page).
- Every pick you make in the player (including "Off") is **remembered per person and per
  film or show**, and wins next time. Another episode gets the closest match (same language,
  same kind: forced, SDH, commentary).
- **Forced subtitles** (only the foreign-language bits) switch on by themselves when the
  audio is in another language.
- **Find subtitles** searches OpenSubtitles through Jellyfin's plugin and adds the file.
- A picture subtitle in its **own file** next to the film (`.idx/.sub`, `.sup`) can't be
  drawn over the TV's original file yet. The TV asks: find a text one, play a converted
  copy, or keep the original without it.

## Player extras

Thumbnails on the seek bar, chapters, skip intro/credits (needs Jellyfin's Intro Skipper
plugin), playback speed, "Ends at" clock, and on the TV a **Playback info** panel (Picture
menu) showing whether it plays the original, the decoder, dropped frames, buffer and memory.

## When something goes wrong

| You see | Likely cause |
|---|---|
| "Can't reach the movie server. Is the server on?" | the server or Jellyfin is down |
| a "Play a converted copy" button | Jellyfin can't send the original to this screen; the reason is on the card |
| a subtitle stuck on "(loading)" | a picture subtitle file on the TV (see above) |
| "The subtitles are still loading" in a browser | the first time, Jellyfin reads the whole file to pull a subtitle out (minutes for a big one). The film plays on and the subtitle appears by itself (`fetchSubtitle` in `static/nl/player-core.js`) |
| stutter on a huge file | check Playback info: buffer and bandwidth |
| dropped frames keep climbing with a full buffer | the TV can't decode this copy (4K H.264, or 60 fps); get another copy (4K HEVC or 1080p) |
| subtitles too low or too high | Position steps: TV `subtitleLift()` in tv-app `PlaybackLogic.kt` (11%, 15%, 19% of the screen height); web `CUE_LINES` in `static/nl/player-core.js` (2, 3, 4 lines up) |
| skip back slow on the TV | check Playback info: "Kept for skip back" (nothing = the TV was short of memory) |

## Where it lives

Server: `services/jellyfin_playback.py`, `services/device_profiles.py`,
`services/nl_track_memory.py`, `services/nl_player_extras.py`, routes in
`web/routes/nl_play.py`. Pages: `static/nl/player-core.js` (the only file that touches the
video or the TV bridge), `player.js`, `subtitles.js`. TV side: see [TV app](tv-app.md).
