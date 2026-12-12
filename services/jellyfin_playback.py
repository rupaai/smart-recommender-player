"""
Jellyfin playback (services/jellyfin_playback.py)

Northern Lights M0: turns one of our media_items into something a browser can play.
- find_item_id(file_path): our file path -> Jellyfin item id (cached, refreshed once on a miss)
- playback_info(jf_id, profile): asks Jellyfin how to play it for a DeviceProfile
- stream_for(item): the URL (always under /nl/jf/, our proxy) plus how it is played

The browser never talks to Jellyfin and never sees the API key: URLs handed out here
point at our own proxy, and the pure helpers below strip any key from URLs and playlists.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import os
import posixpath
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, unquote, urlsplit

from services.device_profiles import BROWSER_PROFILE, TV_PROFILE
from services import nl_picture, nl_settings, nl_track_memory
from services.nl_people import lang_key, pick_audio_index, pick_subtitle_track
from services.nl_subtitle_words import ai_kind
from services.jellyfin_service import JellyfinService

PROXY_PREFIX = "/nl/jf/"
MAX_STREAMING_BITRATE = 20_000_000
_KEY_PARAMS = {"api_key", "apikey", "x-emby-token"}
_URI_ATTR = re.compile(r'URI="([^"]*)"')
# Read-only artwork: Items/<id>/Images/<kind>[/<index>] and nothing else under Items/ (M2).
_IMAGE_PATH = re.compile(r"^Items/[A-Za-z0-9-]{1,64}/Images/(Primary|Backdrop|Thumb|Logo|Banner)(/[0-9]{1,2})?$")
# Seek-bar thumbnails (M7a): Videos/<id>/Trickplay/<tile width>/<sheet number>.jpg and nothing else under Trickplay.
# (The tiles.m3u8 playlist is not used: the server hands the page the geometry as JSON.)
_TRICKPLAY_PATH = re.compile(r"^Videos/[A-Za-z0-9-]{1,64}/Trickplay/[0-9]{2,4}/[0-9]{1,6}\.jpg$")


class JellyfinUnavailable(Exception):
    """Jellyfin is not configured or could not be reached (HTTP 503)."""


class ItemNotFound(Exception):
    """Jellyfin does not know this file (HTTP 404)."""


class NotPlayable(Exception):
    """Jellyfin has no way to play this item for the browser profile (HTTP 415).

    `can_convert` is True when the TV asked for the original file, Jellyfin cannot give it, and a converted
    copy would be possible if the viewer agrees (the TV page then offers a button)."""

    def __init__(self, message: str = "", can_convert: bool = False):
        super().__init__(message)
        self.can_convert = can_convert


PICTURE_SUBTITLE_MESSAGE = "This subtitle is a picture; showing it needs a converted copy (lower quality)."


class SubtitleError(Exception):
    """A subtitle search or download that Jellyfin could not do, in words for the viewer (M5).

    `code` is one of plugin_missing, plugin_unconfigured, limit, not_found, failed, bad_request;
    `status` is the HTTP status our API answers with."""

    def __init__(self, code: str, message: str, status: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------- pure helpers


def strip_api_key(url: str) -> str:
    """Remove api_key= / ApiKey= query parameters (any case); keep everything else as is."""
    if "?" not in url:
        return url
    base, _, rest = url.partition("?")
    query, hash_sep, fragment = rest.partition("#")
    kept = [
        part
        for part in query.split("&")
        if part and part.split("=", 1)[0].lower() not in _KEY_PARAMS
    ]
    out = base + ("?" + "&".join(kept) if kept else "")
    return out + (hash_sep + fragment if hash_sep else "")


def append_token(url: str, token: str) -> str:
    """Adds t=<token> (a cast stream token, M8) to a URL's query, before any #fragment."""
    base, hash_sep, fragment = url.partition("#")
    out = f"{base}{'&' if '?' in base else '?'}t={quote(token, safe='')}"
    return out + (hash_sep + fragment if hash_sep else "")


def rewrite_playlist(text: str, token: Optional[str] = None) -> str:
    """Strip API keys from an .m3u8 body: URI lines, and URI="..." attributes in # tags.
    Other tag lines are left alone. With a cast `token` (M8) every URI also gets t=<token>: the
    Chromecast fetches the segments itself and a relative URI does not inherit the playlist's query."""

    def fix(uri: str) -> str:
        uri = strip_api_key(uri)
        return append_token(uri, token) if token and not uri.lower().startswith("data:") else uri

    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append(line)
        elif stripped.startswith("#"):
            lines.append(_URI_ATTR.sub(lambda m: 'URI="%s"' % fix(m.group(1)), line))
        else:
            lines.append(fix(stripped))
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def safe_proxy_path(path: str) -> Optional[str]:
    """Return the path if the proxy may forward it, else None.

    Only paths under videos/ or Videos/ pass, plus artwork (Items/<id>/Images/<kind>[/<n>],
    GET only; the proxy route has no other method). Anything with '..' (also percent-encoded,
    or double-encoded), backslashes, control characters or empty segments is refused.
    """
    decoded = path
    for _ in range(4):  # defeat %2e%2e and %252e%252e
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    else:
        return None
    if ".." in decoded or "\\" in decoded or "//" in decoded:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        return None
    if "?" in decoded or "#" in decoded:
        return None
    if posixpath.normpath(decoded) != decoded.rstrip("/"):
        return None
    if decoded == path and _TRICKPLAY_PATH.match(path):
        return path
    if decoded.startswith("videos/") or decoded.startswith("Videos/"):
        return path
    if decoded == path and _IMAGE_PATH.match(path):  # artwork ids are plain, never percent-encoded
        return path
    return None


def is_image_path(path: str) -> bool:
    return bool(_IMAGE_PATH.match(path)) or bool(_TRICKPLAY_PATH.match(path))


def is_trickplay_path(path: str) -> bool:
    return bool(_TRICKPLAY_PATH.match(path))


def proxy_url(jellyfin_path: str) -> str:
    """Our proxy URL for a Jellyfin-relative path (with query), with any API key removed."""
    return PROXY_PREFIX + strip_api_key(jellyfin_path).lstrip("/")



# ------------------------------------------------------------- tracks (M1)

_JF_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_TICKS = 10_000_000

_LANGUAGES = {
    "eng": "English", "spa": "Spanish", "fra": "French", "fre": "French", "deu": "German",
    "ger": "German", "ita": "Italian", "por": "Portuguese", "jpn": "Japanese", "kor": "Korean",
    "zho": "Chinese", "chi": "Chinese", "rus": "Russian", "ara": "Arabic", "hin": "Hindi",
    "ben": "Bengali", "nld": "Dutch", "dut": "Dutch", "swe": "Swedish", "nor": "Norwegian",
    "dan": "Danish", "fin": "Finnish", "pol": "Polish", "tur": "Turkish", "hun": "Hungarian",
    "ces": "Czech", "cze": "Czech", "ell": "Greek", "gre": "Greek", "heb": "Hebrew",
    "tha": "Thai", "vie": "Vietnamese", "ind": "Indonesian", "ukr": "Ukrainian",
    "ron": "Romanian", "rum": "Romanian", "bul": "Bulgarian", "hrv": "Croatian", "srp": "Serbian",
    "fas": "Persian", "per": "Persian", "urd": "Urdu", "tam": "Tamil", "tel": "Telugu",
}
_AUDIO_CODECS = {
    "aac": "AAC", "ac3": "AC3", "eac3": "E-AC-3", "dts": "DTS", "truehd": "TrueHD", "flac": "FLAC",
    "opus": "Opus", "mp3": "MP3", "vorbis": "Vorbis", "pcm_s16le": "PCM", "pcm_s24le": "PCM",
}
_CHANNELS = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}
_IMAGE_SUB_CODECS = {
    "pgssub": "PGS", "pgs": "PGS", "hdmv_pgs_subtitle": "PGS", "dvdsub": "VobSub",
    "dvd_subtitle": "VobSub", "vobsub": "VobSub", "dvbsub": "DVB", "dvb_subtitle": "DVB", "xsub": "XSUB",
}


def valid_jellyfin_id(value: str) -> bool:
    return bool(value) and bool(_JF_ID.match(value))


def seconds_to_ticks(seconds: float) -> int:
    return int(round(max(0.0, float(seconds or 0)) * _TICKS))


# TranscodeReasons (Jellyfin's TranscodeReason enum) that leave the video alone: the container is repackaged or only
# the sound is converted. The laptop accepts an HLS stream only when every reason is one of these. Everything else
# means the picture itself is re-encoded (or may be): VideoCodecNotSupported, VideoProfileNotSupported,
# VideoRangeTypeNotSupported (also Dolby Vision), VideoLevelNotSupported, VideoResolutionNotSupported,
# VideoBitDepthNotSupported, VideoFramerateNotSupported, RefFramesNotSupported, AnamorphicVideoNotSupported,
# InterlacedVideoNotSupported, VideoBitrateNotSupported, ContainerBitrateExceedsLimit (a bitrate cap makes Jellyfin
# re-encode), SubtitleCodecNotSupported (burn-in), UnknownVideoStreamInfo, StreamCountExceedsLimit.
VIDEO_COPY_REASONS = frozenset({
    "ContainerNotSupported",
    "AudioCodecNotSupported",
    "AudioChannelsNotSupported",
    "AudioProfileNotSupported",
    "AudioSampleRateNotSupported",
    "AudioBitDepthNotSupported",
    "AudioBitrateNotSupported",
    "SecondaryAudioNotSupported",
    "AudioIsExternal",
    "DirectPlayError",
})
_VIDEO_CODEC_ALIASES = {"h265": "hevc", "avc": "h264", "x264": "h264", "x265": "hevc"}


def _norm_video_codec(name: Any) -> str:
    codec = str(name or "").strip().lower()
    return _VIDEO_CODEC_ALIASES.get(codec, codec)


def original_picture_playlist(transcoding_url: str) -> str:
    """The stream playlist (main.m3u8) instead of Jellyfin's list of choices (master.m3u8), same settings.

    For an HDR film (HDR10, HDR10+, Dolby Vision) Jellyfin 10.11's master.m3u8 offers two streams at the same bitrate:
    the copied picture, and an h264 SDR copy (VideoCodec=h264&AllowVideoStreamCopy=false) "for older players". On a
    screen that isn't HDR (a MacBook Air) hls.js picks the SDR one, so the picture was re-encoded with dull colours and
    slow seeks (seen on mars, 2026-11-02, "Michael (2026)" and "The Menu"). main.m3u8 is the copied stream itself."""
    head, sep, query = transcoding_url.partition("?")
    if head.endswith("/master.m3u8"):
        head = head[: -len("master.m3u8")] + "main.m3u8"
    return head + sep + query


def video_is_copied(transcoding_url: Any, source_video_codec: Any) -> bool:
    """Does Jellyfin's HLS stream carry the file's video as it is (a remux), judged from its TranscodingUrl?
    True only when every TranscodeReason is a container or audio one (VIDEO_COPY_REASONS), the URL does not say
    AllowVideoStreamCopy=false, and its VideoCodec list contains the source video codec. Anything unclear is False."""
    if not transcoding_url or not source_video_codec:
        return False
    if any(r not in VIDEO_COPY_REASONS for r in nl_picture.transcode_reasons(transcoding_url)):
        return False
    try:
        query = parse_qs(urlsplit(str(transcoding_url)).query, keep_blank_values=True)
    except ValueError:
        return False
    params = {k.lower(): v for k, v in query.items()}
    if any(str(v).strip().lower() == "false" for v in params.get("allowvideostreamcopy", [])):
        return False
    codecs = {_norm_video_codec(c) for v in params.get("videocodec", []) for c in v.split(",") if c.strip()}
    return _norm_video_codec(source_video_codec) in codecs


def _language_name(stream: Dict[str, Any]) -> str:
    name = stream.get("DisplayLanguage")
    if name:
        return str(name)
    code = (stream.get("Language") or "").lower()
    if not code or code == "und":
        return "Unknown"
    return _LANGUAGES.get(code, code.upper())


def _is_image_subtitle(stream: Dict[str, Any]) -> bool:
    codec = (stream.get("Codec") or "").lower()
    if codec in _IMAGE_SUB_CODECS:
        return True
    if "IsTextSubtitleStream" in stream:
        return not stream["IsTextSubtitleStream"]
    return False


def audio_label(stream: Dict[str, Any]) -> str:
    parts = [_language_name(stream)]
    ch = stream.get("Channels")
    if ch:
        parts.append(_CHANNELS.get(int(ch), f"{ch}ch"))
    codec = (stream.get("Codec") or "").lower()
    if codec:
        parts.append(_AUDIO_CODECS.get(codec, codec.upper()))
    label = " \u00b7 ".join(parts)
    if "commentary" in (stream.get("Title") or "").lower():
        label += " (Commentary)"
    elif nl_picture.is_audio_description(stream):
        label += " (AD)"   # M10c, P24: a narrator describing the picture
    return label


def subtitle_label(stream: Dict[str, Any]) -> str:
    name = _language_name(stream)
    if stream.get("IsHearingImpaired"):
        name += " (SDH)"
    parts = [name]
    if stream.get("IsForced"):
        parts.append("Forced")
    if _is_image_subtitle(stream):
        parts.append(_IMAGE_SUB_CODECS.get((stream.get("Codec") or "").lower(), "Image"))
    return " \u00b7 ".join(parts)


_TEXT_SUB_CODECS = {"subrip": "SRT", "srt": "SRT", "ass": "ASS", "ssa": "SSA", "webvtt": "WebVTT", "vtt": "WebVTT",
                    "mov_text": "Text", "text": "Text"}


def _title_hint(stream: Dict[str, Any], label: str) -> str:
    """The stream's own title ("Full", "Signs & Songs", "English SDH") when it says more than the label already does."""
    title = " ".join((stream.get("Title") or "").split())[:40]
    if not title:
        return ""
    words = set(re.findall(r"[a-z]+", title.lower()))
    known = set(re.findall(r"[a-z]+", label.lower())) | {"subtitle", "subtitles", "sub", "subs"}
    return title if words - known else ""


def _name_duplicates(subs: list, streams: Dict[int, Dict[str, Any]]) -> None:
    """Two subtitles named the same ("English", "English") can't be told apart in the menu (Labiba, 2026-11-14:
    L.A. Confidential). Tracks that share a name get what tells them apart: the stream's own title, "downloaded"
    for a file next to the film, or the format; a number if they are still the same."""
    def groups():
        by: Dict[str, list] = {}
        for t in subs:
            by.setdefault(t["label"], []).append(t)
        return [g for g in by.values() if len(g) > 1]

    for group in groups():
        for t in group:
            st = streams.get(t["index"], {})
            hint = _title_hint(st, t["label"])
            if not hint and t.get("is_external"):
                hint = "downloaded"
            if not hint and not t.get("picture"):
                hint = _TEXT_SUB_CODECS.get((t.get("codec") or "").lower(), "")
            if hint:
                t["label"] += " \u00b7 " + hint
    for group in groups():
        for n, t in enumerate(group[1:], start=2):
            t["label"] += f" ({n})"


_SUB_EXT = re.compile(r"Stream\.[A-Za-z0-9]+$")


def _subtitle_url(stream: Dict[str, Any], jf_id: str, source_id: str) -> str:
    """Proxied WebVTT URL for a text subtitle (API key stripped, only under Videos/)."""
    delivery = stream.get("DeliveryUrl")
    if delivery and stream.get("DeliveryMethod") == "External":
        rel = strip_api_key(delivery).lstrip("/")
        path, sep, query = rel.partition("?")
        # Jellyfin names the file after the subtitle's own format (Stream.srt, Stream.ass) when the device profile
        # lists it. Every player of ours reads WebVTT only (the TV app tells Media3 it is WebVTT), and Jellyfin
        # converts on the fly when asked for .vtt, so always ask for .vtt.
        path = _SUB_EXT.sub("Stream.vtt", path)
        if safe_proxy_path(path) is not None:
            return PROXY_PREFIX + path + sep + query
    return proxy_url(f"Videos/{jf_id}/{source_id}/Subtitles/{stream.get('Index')}/0/Stream.vtt")


def extract_tracks(media_source: Dict[str, Any], jf_id: str, source_id: str, embedded: bool = False) -> Dict[str, list]:
    """Audio and subtitle tracks from MediaSources[n].MediaStreams, ready for the browser.
    `embedded` (the TV, which plays the original file): every subtitle inside the file, text or picture, gets kind
    "embedded" and `order`, its 0-based position among the file's own subtitle streams (external subtitle files do not
    count). The app selects that track in Media3, which reads it from the file it is already playing; nothing is burned
    in, and Jellyfin never has to extract it (it extracts every subtitle at once, reading the whole film first, which
    took hours on an 80 GB remux and timed the TV player out). External subtitle files keep their Stream.vtt URLs.
    `picture` says whether a track is drawn from pictures (PGS, VobSub) rather than text."""
    audio, subs = [], []
    embedded_seen = 0
    for st in media_source.get("MediaStreams") or []:
        kind = st.get("Type")
        if kind not in ("Audio", "Subtitle") or st.get("Index") is None:
            continue
        track = {
            "index": st["Index"],
            "language": st.get("Language") or "",
            "display_title": st.get("DisplayTitle") or "",
            "codec": st.get("Codec") or "",
            "channels": st.get("Channels"),
            "is_default": bool(st.get("IsDefault")),
            "is_forced": bool(st.get("IsForced")),
            "is_hearing_impaired": bool(st.get("IsHearingImpaired")),
            "is_external": bool(st.get("IsExternal")),
            "delivery_method": st.get("DeliveryMethod") or "",
        }
        if kind == "Audio":
            track["label"] = audio_label(st)
            track["is_audio_description"] = nl_picture.is_audio_description(st)
            audio.append(track)
        else:
            image = _is_image_subtitle(st)
            track["label"] = subtitle_label(st)
            track["kind"] = "image" if image else "text"
            track["picture"] = image
            if st.get("IsExternal") and st.get("Path"):
                # The file's own name (never its folder), so "Fix timing" can name it (services/nl_subtitle_sync.py).
                track["file"] = str(st["Path"]).replace("\\", "/").rsplit("/", 1)[-1]
                # Our own files (services/nl_auto_subtitles.py): "English · AI-timed", "English · AI subtitles".
                track["ai"] = ai_kind(track["file"])
                if track["ai"]:
                    track["label"] += " \u00b7 " + ("AI-timed" if track["ai"] == "timed" else "AI subtitles")
            if embedded and not st.get("IsExternal"):
                track["kind"] = "embedded"
                track["order"] = embedded_seen
                track["url"] = None
                embedded_seen += 1
            else:
                track["url"] = None if image else _subtitle_url(st, jf_id, source_id)
            subs.append(track)
    _name_duplicates(subs, {st.get("Index"): st for st in media_source.get("MediaStreams") or [] if st.get("Type") == "Subtitle"})
    return {"audio_tracks": audio, "subtitle_tracks": subs}


def forced_subtitle_index(tracks: Dict[str, list], audio_index: Optional[int], lang: Optional[str]) -> Optional[int]:
    """TV: the forced subtitle track (foreign-language lines only) to switch on by itself, when the chosen audio is not
    in the viewer's language. Text before picture. None when the languages match, or there is no such track."""
    want = lang_key(lang)
    if not want:
        return None
    audio = next((t for t in tracks["audio_tracks"] if t["index"] == audio_index), None)
    if audio is None or lang_key(audio.get("language")) in ("", want):
        return None
    forced = [t for t in tracks["subtitle_tracks"] if t.get("is_forced") and lang_key(t.get("language")) == want]
    forced.sort(key=lambda t: bool(t.get("picture", t.get("kind") == "image")))
    return forced[0]["index"] if forced else None


# ------------------------------------------------------ remote subtitles (M5)

_SUB_LANGUAGE = re.compile(r"^[a-z]{3}$")
# Jellyfin's subtitle ids are "<provider>_<id>" (base64url-ish); never a path separator or a leading dot.
_SUB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.,:=+~-]{0,511}$")
MAX_SUBTITLE_RESULTS = 50
_LIMIT_WORDS = re.compile(r"download limit|rate.?limit|limit (?:reached|exceeded)|quota|too many requests|exceeded|throttl", re.I)
_SDH_WORDS = re.compile(r"\b(sdh|hearing[ ._-]?impaired)\b", re.I)
_FORCED_WORDS = re.compile(r"\bforced\b", re.I)

LIMIT_MESSAGE = "The daily subtitle download limit is reached. Try again tomorrow."
PLUGIN_MISSING_MESSAGE = (
    "Jellyfin has no subtitle plugin. Install OpenSubtitles in Jellyfin (Dashboard > Plugins) and sign in."
)
PLUGIN_UNCONFIGURED_MESSAGE = (
    "Jellyfin's subtitle plugin isn't signed in. Open Dashboard > Plugins > Open Subtitles and enter your account."
)


def _body_text(resp: Any) -> str:
    try:
        return str(resp.text or "")[:500]
    except Exception:
        return ""


def valid_language(value: Any) -> bool:
    """A three-letter lowercase ISO 639-2 code, e.g. eng. Anything else never reaches Jellyfin."""
    return isinstance(value, str) and bool(_SUB_LANGUAGE.match(value))


def valid_subtitle_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_SUB_ID.match(value)) and ".." not in value


def language_name(code: str) -> str:
    return _LANGUAGES.get((code or "").lower(), (code or "").upper() or "Unknown")


def _to_float(value: Any) -> Optional[float]:
    try:
        return round(float(value), 1) if value is not None else None
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_subtitle_results(data: Any) -> list:
    """Jellyfin's RemoteSubtitleInfo list -> what the page shows, best first.

    Hash-matched results (the file's own hash was found at the provider: in sync) come first, then
    the most downloaded. SDH and forced come from the flags when the plugin sets them, else from the name."""
    out = []
    for r in data if isinstance(data, list) else []:
        if not isinstance(r, dict) or not r.get("Id"):
            continue
        name = str(r.get("Name") or "")
        lang = str(r.get("ThreeLetterISOLanguageName") or "").lower()
        out.append({
            "id": str(r["Id"]),
            "name": name,
            "language": lang,
            "language_name": language_name(lang) if lang else "",
            "format": str(r.get("Format") or ""),
            "provider": str(r.get("ProviderName") or ""),
            "rating": _to_float(r.get("CommunityRating")),
            "downloads": _to_int(r.get("DownloadCount")),
            "hash_match": bool(r.get("IsHashMatch")),
            "hearing_impaired": bool(r.get("HearingImpaired")) or bool(_SDH_WORDS.search(name)),
            "forced": bool(r.get("Forced")) or bool(_FORCED_WORDS.search(name)),
        })
    out.sort(key=lambda x: (not x["hash_match"], -(x["downloads"] or 0), -(x["rating"] or 0.0)))
    return out[:MAX_SUBTITLE_RESULTS]


def subtitle_error_for(status: int, body: str, action: str) -> SubtitleError:
    """Map a Jellyfin failure (`action` is "search" or "download") to a friendly error.
    Plugin problems cannot always be told apart by status; the service refines a 5xx or a 404
    with a plugin check (see JellyfinPlayback._refine_subtitle_error)."""
    if status == 429 or (status >= 400 and _LIMIT_WORDS.search(body or "")):
        return SubtitleError("limit", LIMIT_MESSAGE, 429)
    if status in (401, 403):
        return SubtitleError("plugin_unconfigured", PLUGIN_UNCONFIGURED_MESSAGE, 409)
    if status == 404 and action == "download":
        return SubtitleError("not_found", "That subtitle isn't available any more. Search again.", 404)
    if status == 404:
        return SubtitleError("plugin_missing", PLUGIN_MISSING_MESSAGE, 409)
    verb = "search for" if action == "search" else "download"
    return SubtitleError("failed", f"Jellyfin couldn't {verb} subtitles right now ({status}).", 502)


# --------------------------------------------------------------------- service


class JellyfinPlayback:
    # The app and Jellyfin see the same paths (both mount media at /media); tests replace this.
    file_exists = staticmethod(os.path.exists)

    def __init__(self, jellyfin_service: JellyfinService):
        self.jf = jellyfin_service
        self._ids: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._resolved_user: Optional[str] = None
        self._resolved_users: Dict[str, str] = {}
        self._as_user: contextvars.ContextVar = contextvars.ContextVar("nl_jellyfin_user", default=None)
        self._last_refresh: Optional[float] = None  # never scanned

    def _require(self) -> None:
        if not self.jf.configured or not (self.jf.user_id or self._as_user.get()):
            raise JellyfinUnavailable(
                "Jellyfin is not configured (set JELLYFIN_URL, JELLYFIN_API_KEY and JELLYFIN_USER_ID in .env)."
            )

    @contextlib.contextmanager
    def as_user(self, raw_user: Optional[str]):
        """Everything inside the block that asks for "the user" (progress, resume, UserData) uses this
        Jellyfin user (an id or a user name) instead of JELLYFIN_USER_ID. None = the default user.
        Set inside the worker thread that makes the calls, so concurrent requests never mix users."""
        token = self._as_user.set(raw_user or None)
        try:
            yield
        finally:
            self._as_user.reset(token)

    def resolve_user(self, raw: Optional[str], label: str = "JELLYFIN_USER_ID") -> str:
        """A configured Jellyfin user as Jellyfin's 32-hex id. A user *name* is accepted too and looked
        up once via GET /Users, since the id is easy to confuse with the login name."""
        raw = (raw or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{32}", raw.replace("-", "")):
            return raw
        cached = self._resolved_users.get(raw.lower())
        if cached:
            return cached
        users = self._request("GET", "/Users") or []
        for u in users:
            if str(u.get("Name", "")).lower() == raw.lower() and u.get("Id"):
                self._resolved_users[raw.lower()] = u["Id"]
                return u["Id"]
        raise JellyfinUnavailable(
            f"{label} ({raw!r}) is not a Jellyfin user id or user name. "
            "Find the id in Jellyfin: Dashboard > Users > the user (it's in the page address)."
        )

    def _user_id(self) -> str:
        """The Jellyfin user calls are made for: the as_user() override, else JELLYFIN_USER_ID."""
        override = self._as_user.get()
        if override:
            self._require()
            return self.resolve_user(override, "northern_lights.people jellyfin_user_id")
        if self._resolved_user:
            return self._resolved_user
        self._require()
        raw = (self.jf.user_id or "").strip()
        self._resolved_user = self.resolve_user(raw)
        return self._resolved_user

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        self._require()
        try:
            resp = self.jf.session.request(method, f"{self.jf.base_url}{path}", timeout=15, **kwargs)
        except Exception as e:  # connection refused, timeout, DNS
            raise JellyfinUnavailable(f"Jellyfin could not be reached ({type(e).__name__}).") from e
        if resp.status_code >= 400:
            raise JellyfinUnavailable(f"Jellyfin answered {resp.status_code} for {path.split('?')[0]}.")
        try:
            return resp.json()
        except ValueError as e:
            raise JellyfinUnavailable("Jellyfin sent a reply that isn't JSON.") from e

    def _refresh_ids(self) -> None:
        data = self._request(
            "GET",
            "/Items",
            params={
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Episode",
                "Fields": "Path",
                "UserId": self._user_id(),
            },
        )
        self._ids = {
            it["Path"]: it["Id"] for it in (data.get("Items") or []) if it.get("Path") and it.get("Id")
        }
        self._last_refresh = time.monotonic()

    def known_ids(self, paths: Any, max_age: float = 60.0) -> Dict[str, str]:
        """{path: Jellyfin id} for the given paths. One library scan at most per `max_age`
        seconds, and only when a path is missing from the cache (a file Jellyfin does not
        know must not cause a scan on every page view)."""
        paths = list(paths)
        with self._lock:
            if any(p not in self._ids for p in paths) and (
                self._last_refresh is None or time.monotonic() - self._last_refresh >= max_age
            ):
                self._refresh_ids()
            return {p: self._ids[p] for p in paths if p in self._ids}

    def find_item_id(self, file_path: str) -> Optional[str]:
        """Jellyfin id for one of our file paths, or None. Refreshes the cache once on a miss."""
        with self._lock:
            if file_path in self._ids:
                return self._ids[file_path]
            self._refresh_ids()
            return self._ids.get(file_path)

    def playback_info(
        self,
        jf_id: str,
        profile: Optional[Dict[str, Any]] = None,
        audio_index: Optional[int] = None,
        subtitle_index: Optional[int] = None,
        start_seconds: float = 0.0,
        direct_play: bool = True,
        direct_stream: bool = True,
        max_bitrate: Optional[int] = None,
        media_source_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """`max_bitrate` (bit/s, M10c) is the highest stream rate to allow, from the viewer's quality choice. It only ever
        lowers the profile's own ceiling; a file above it cannot direct play, so Jellyfin converts it.
        `media_source_id`: Jellyfin applies the audio and subtitle choice only to the media source named here; without
        it both are ignored and Jellyfin judges the file with its own default tracks."""
        profile = copy.deepcopy(profile or BROWSER_PROFILE)
        ceiling = int(profile.get("MaxStreamingBitrate") or MAX_STREAMING_BITRATE)
        if max_bitrate and max_bitrate < ceiling:
            ceiling = int(max_bitrate)
            profile["MaxStreamingBitrate"] = ceiling
            profile["MaxStaticBitrate"] = min(int(profile.get("MaxStaticBitrate") or ceiling), ceiling)
        body: Dict[str, Any] = {
            "DeviceProfile": profile,
            # Jellyfin checks the file against this request-level limit as well as the profile's, so it must be
            # the same ceiling: a fixed 20 Mbps here made every remux "ContainerBitrateExceedsLimit" on the TV.
            "MaxStreamingBitrate": ceiling,
            "EnableDirectPlay": direct_play,
            "EnableDirectStream": direct_stream,
            "EnableTranscoding": True,
            "AutoOpenLiveStream": False,
        }
        params: Dict[str, Any] = {"UserId": self._user_id()}
        if media_source_id:
            body["MediaSourceId"] = params["MediaSourceId"] = media_source_id
        if audio_index is not None:
            body["AudioStreamIndex"] = params["AudioStreamIndex"] = audio_index
        if subtitle_index is not None:
            body["SubtitleStreamIndex"] = params["SubtitleStreamIndex"] = subtitle_index
            if subtitle_index >= 0:
                # Picture subtitles cannot go to the browser as text: ask Jellyfin to burn them in.
                profile["SubtitleProfiles"] = list(profile.get("SubtitleProfiles") or []) + [
                    {"Format": codec, "Method": "Encode"} for codec in sorted(_IMAGE_SUB_CODECS)
                ]
        if start_seconds and start_seconds > 0:
            body["StartTimeTicks"] = params["StartTimeTicks"] = seconds_to_ticks(start_seconds)
        return self._request("POST", f"/Items/{jf_id}/PlaybackInfo", params=params, json=body)

    def _send(self, method: str, path: str, **kwargs: Any) -> None:
        """A Jellyfin call whose reply we do not need (progress reports return 204)."""
        self._require()
        try:
            resp = self.jf.session.request(method, f"{self.jf.base_url}{path}", timeout=15, **kwargs)
            resp.raise_for_status()
        except Exception as e:
            raise JellyfinUnavailable(f"Jellyfin could not be reached ({type(e).__name__}).") from e

    def _send_status(self, method: str, path: str, **kwargs: Any) -> int:
        """Like _send but answers the HTTP status (a connection failure still raises JellyfinUnavailable)."""
        self._require()
        try:
            return int(self.jf.session.request(method, f"{self.jf.base_url}{path}", timeout=15, **kwargs).status_code)
        except Exception as e:
            raise JellyfinUnavailable(f"Jellyfin could not be reached ({type(e).__name__}).") from e

    def item_details(self, jf_id: str) -> Dict[str, Any]:
        """The Jellyfin item for our user (UserData, episode numbers). {} if it cannot be read."""
        try:
            return self._request("GET", f"/Users/{self._user_id()}/Items/{jf_id}") or {}
        except JellyfinUnavailable:
            return {}

    def media_segments(self, jf_id: str) -> Any:
        """`GET /MediaSegments/{id}` for Intro and Outro (Jellyfin 10.10+; the segments come from a provider such as
        the Intro Skipper plugin). {} when Jellyfin is old, has no provider, or can't be read: never raises."""
        if not valid_jellyfin_id(jf_id or ""):
            return {}
        try:
            self._require()
            resp = self.jf.session.request(
                "GET", f"{self.jf.base_url}/MediaSegments/{jf_id}",
                params={"includeSegmentTypes": ["Intro", "Outro"]}, timeout=10,
            )
            if resp.status_code != 200:
                return {}
            return resp.json()
        except Exception:  # noqa: BLE001 - segments are optional
            return {}

    def report_progress(
        self,
        event: str,
        jf_id: str,
        play_session_id: str,
        media_source_id: str,
        position_seconds: float,
        paused: bool = False,
        play_method: str = "DirectPlay",
        user: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        """Tell Jellyfin where the viewer is: the session report as before M4 (Jellyfin's own housekeeping,
        e.g. ending a transcode). With `user` (a configured person's Jellyfin user, M4) the position is
        also written to that user's UserData, so "Both of us" can report one playback to two users.
        The user-scoped PlayingItems endpoints are not used: Jellyfin 10.11 ignores their userId and
        attributes them to the caller's session (the API key), not to the user.

        For the same reason Jellyfin never marks the title watched for that user by itself, so `finished`
        (the viewer got to the end or into the credits) writes Played as well; on "stop" the position goes
        back to 0, as Jellyfin does. Without that, nothing was ever "watched": no Recently Watched row, and
        the watched cleanup found nothing to delete."""
        paths = {
            "start": "/Sessions/Playing",
            "progress": "/Sessions/Playing/Progress",
            "stop": "/Sessions/Playing/Stopped",
        }
        if event not in paths:
            raise ValueError("event must be start, progress or stop")
        ticks = seconds_to_ticks(position_seconds)
        source = media_source_id or jf_id
        body = {
            "ItemId": jf_id,
            "MediaSourceId": source,
            "PlaySessionId": play_session_id,
            "PositionTicks": ticks,
            "IsPaused": bool(paused),
            "PlayMethod": play_method or "DirectPlay",
            "CanSeek": True,
        }
        self._send("POST", paths[event], json=body)
        if event != "start" and (user or finished):
            uid = self.resolve_user(user, "northern_lights.people jellyfin_user_id") if user else self._user_id()
            data: Dict[str, Any] = {
                "PlaybackPositionTicks": 0 if (finished and event == "stop") else ticks,
                "LastPlayedDate": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z"),
            }
            if finished:
                data["Played"] = True
            status = self._send_status(
                "POST",
                f"/UserItems/{jf_id}/UserData",
                params={"userId": uid},
                json=data,
            )
            if status >= 400:
                raise JellyfinUnavailable(f"Jellyfin answered {status} when saving the position.")

    def set_played(self, jf_id: str, played: bool) -> None:
        if not valid_jellyfin_id(jf_id):
            raise ValueError("bad item id")
        self._send("POST" if played else "DELETE", f"/Users/{self._user_id()}/PlayedItems/{jf_id}")

    def reset_user_data(self, jf_id: str) -> None:
        """"Mark unwatched for me" (M9a): clears this one user's played flag and resume position for one
        item. Runs as the current `as_user` person; nobody else's data is touched. The same per-user
        calls the M4 code uses: DELETE /Users/{id}/PlayedItems/{item}, then the position is zeroed with
        POST /UserItems/{item}/UserData?userId= (Jellyfin 10.11)."""
        if not valid_jellyfin_id(jf_id):
            raise ValueError("bad item id")
        uid = self._user_id()
        self._send("DELETE", f"/Users/{uid}/PlayedItems/{jf_id}")
        status = self._send_status(
            "POST", f"/UserItems/{jf_id}/UserData", params={"userId": uid},
            json={"Played": False, "PlaybackPositionTicks": 0},
        )
        if status >= 400:
            raise JellyfinUnavailable(f"Jellyfin answered {status} when clearing the position.")

    # ------------------------------------------------------------ subtitles (M5)

    def _subtitle_item_id(self, item: Dict[str, Any]) -> str:
        sources = item.get("sources") or []
        if not sources:
            raise ItemNotFound("This item has no media file.")
        file_path = sources[0]["file_path"]
        if not self.file_exists(file_path):
            raise ItemNotFound("This movie's file isn't on disk any more (moved or deleted). Rescan the library.")
        jf_id = self.find_item_id(file_path)
        if not jf_id:
            raise ItemNotFound("Jellyfin does not know this file yet.")
        if not valid_jellyfin_id(jf_id):
            raise ItemNotFound("Jellyfin sent an item id we can't use.")
        return jf_id

    def _subtitle_call(self, method: str, path: str) -> Any:
        """One Jellyfin subtitle call; the caller reads the status. A dead connection is JellyfinUnavailable."""
        self._require()
        try:
            return self.jf.session.request(method, f"{self.jf.base_url}{path}", timeout=45)
        except Exception as e:
            raise JellyfinUnavailable(f"Jellyfin could not be reached ({type(e).__name__}).") from e

    def subtitle_plugin_active(self) -> Optional[bool]:
        """Is a subtitle provider plugin installed and active? None when Jellyfin won't say (GET /Plugins is admin only)."""
        try:
            resp = self._subtitle_call("GET", "/Plugins")
            if resp.status_code != 200:
                return None
            plugins = resp.json()
        except Exception:
            return None
        if not isinstance(plugins, list):
            return None
        for p in plugins:
            if isinstance(p, dict) and "subtitle" in str(p.get("Name") or "").lower():
                if str(p.get("Status") or "Active").lower() in ("active", "restart"):
                    return True
        return False

    def _refine_subtitle_error(self, err: SubtitleError) -> SubtitleError:
        """A failed call may just mean there is no subtitle plugin: say so when we can tell."""
        if err.code in ("failed", "plugin_missing") and self.subtitle_plugin_active() is False:
            return SubtitleError("plugin_missing", PLUGIN_MISSING_MESSAGE, 409)
        return err

    def search_subtitles(self, item: Dict[str, Any], language: str) -> Dict[str, Any]:
        """Remote subtitles for one title: {language, language_name, results}. Raises SubtitleError."""
        if not valid_language(language):
            raise SubtitleError("bad_request", "That language isn't valid.", 400)
        jf_id = self._subtitle_item_id(item)
        resp = self._subtitle_call("GET", f"/Items/{jf_id}/RemoteSearch/Subtitles/{language}")
        if resp.status_code >= 400:
            raise self._refine_subtitle_error(subtitle_error_for(resp.status_code, _body_text(resp), "search"))
        try:
            data = resp.json()
        except ValueError:
            data = []
        results = parse_subtitle_results(data)
        if not results and self.subtitle_plugin_active() is False:
            raise SubtitleError("plugin_missing", PLUGIN_MISSING_MESSAGE, 409)
        return {"language": language, "language_name": language_name(language), "results": results}

    def refresh_file(self, file_path: str) -> bool:
        """Asks Jellyfin to look at one item again (new subtitle files next to it). False if it doesn't know it."""
        jf_id = self.find_item_id(file_path)
        if not jf_id or not valid_jellyfin_id(jf_id):
            return False
        status = self._send_status("POST", f"/Items/{jf_id}/Refresh", params={
            "MetadataRefreshMode": "Default", "ImageRefreshMode": "None",
            "ReplaceAllMetadata": "false", "ReplaceAllImages": "false"})
        return status < 400

    def download_subtitle(self, item: Dict[str, Any], subtitle_id: str) -> None:
        """Ask Jellyfin to fetch one remote subtitle and save it next to the file. Raises SubtitleError."""
        if not valid_subtitle_id(subtitle_id):
            raise SubtitleError("bad_request", "That subtitle id isn't valid.", 400)
        jf_id = self._subtitle_item_id(item)
        resp = self._subtitle_call("POST", f"/Items/{jf_id}/RemoteSearch/Subtitles/{quote(subtitle_id, safe='')}")
        if resp.status_code >= 400:
            raise self._refine_subtitle_error(subtitle_error_for(resp.status_code, _body_text(resp), "download"))

    def _cannot_play_message(self, jf_id: str, ms: Optional[Dict[str, Any]], code: str, device: str, original: bool = False) -> str:
        """The 415 text when Jellyfin has no way to play a file here (P20): names the codecs when they can be read,
        e.g. "This browser can't play this format (HEVC video, DTS sound) and Jellyfin has no way to convert it (NoCompatibleStream)."."""
        formats = nl_picture.formats_of(ms, None) if ms else {}
        if not formats.get("video") and not formats.get("audio"):
            try:
                details = self.item_details(jf_id)
                sources = details.get("MediaSources") or []
                streams = (details.get("MediaStreams") or []) or (sources[0].get("MediaStreams") if sources else []) or []
                formats = nl_picture.formats_of({"MediaStreams": streams}, None)
            except Exception:  # noqa: BLE001 - the codec names are a nicety
                formats = {}
        named = [f"{formats[k]} {w}" for k, w in (("video", "video"), ("audio", "sound")) if formats.get(k)]
        where = f" ({', '.join(named)})" if named else ""
        if original:
            return f"{device} can't play the original file as it is{where}. Jellyfin said: {code}."
        return f"{device} can't play this format{where} and Jellyfin has no way to convert it ({code})."

    def stream_for(
        self,
        item: Dict[str, Any],
        audio_index: Optional[int] = None,
        subtitle_index: Optional[int] = None,
        start_seconds: float = 0.0,
        profile: Optional[Dict[str, Any]] = None,
        prefer: Optional[Dict[str, Any]] = None,
        max_kbps: Optional[int] = None,
        device: str = "This browser",
        allow_conversion: bool = False,
        copy_video_only: bool = False,
    ) -> Dict[str, Any]:
        """`copy_video_only` (the laptop app, when the viewer has not agreed to a converted copy): the video must reach the
        browser untouched. The file itself (direct play) is fine, and so is an HLS stream in which Jellyfin copies the video
        and at most converts the audio (`video_is_copied`). Anything else, or a picture subtitle (burn-in re-encodes the
        video), raises NotPlayable(can_convert=True). Picture subtitles are never the default then.
        `allow_conversion`: for the TV profile the answer is always the original file (static URL, `audio_order` says
        which audio track of the file to select, picture subtitles are not burned in, the viewer's quality cap is not
        applied); when Jellyfin cannot give that, NotPlayable(can_convert=True) is raised unless this is True, which
        brings back the conversion path below.
        `max_kbps` (M10c) is the viewer's quality choice (None = Auto): the highest stream rate to ask for.
        `device` ("This TV" / "This browser") is how the conversion note names the screen.
        `prefer` ({audio_lang, subtitle_lang, subtitles_on}, from the viewer's prefs, M4) picks the
        default tracks when the caller did not ask for any: audio in the preferred language, and a
        subtitle track when subtitles are on by default (picture subtitles are burned in from the start;
        a text track is reported as `default_subtitle_index` for the page to switch on).
        `prefer["memory"]` ({audio, subtitle} from nl_track_memory) is the viewer's last choice for this title; it wins
        over the language prefs when a track still matches, and a saved "Off" keeps subtitles off (forced ones too)."""
        sources = item.get("sources") or []
        if not sources:
            raise ItemNotFound("This item has no media file.")
        file_path = sources[0]["file_path"]
        if not self.file_exists(file_path):
            # Jellyfin would answer every segment with a 500 (ffmpeg can't open the input).
            raise ItemNotFound(
                "This movie's file isn't on disk any more (moved or deleted). Rescan the library."
            )
        jf_id = self.find_item_id(file_path)
        if not jf_id:
            raise ItemNotFound("Jellyfin does not know this file yet.")

        original_only = profile is TV_PROFILE and not allow_conversion
        if original_only:
            # The original is never lowered, and a track choice never reaches Jellyfin (the app switches inside the file).
            max_kbps = None
            subtitle_index = None
        requested_subtitle = subtitle_index
        if copy_video_only and not original_only:
            # A subtitle index is checked below (a picture track needs burn-in); text tracks are side files, never sent.
            if subtitle_index is not None and subtitle_index >= 0:
                subtitle_index = None
        cap = nl_settings.effective_cap_bps(int((profile or BROWSER_PROFILE).get("MaxStreamingBitrate") or 0) or None, max_kbps) if max_kbps else None

        def pinfo(audio, sub, start, **kw):
            if profile is not TV_PROFILE:
                return self.playback_info(jf_id, profile, audio, sub, start, max_bitrate=cap, **kw)
            if original_only:
                audio = None
            if original_only or sub is None:
                # No subtitle (-1), not Jellyfin's default: the app switches subtitles inside the file itself. Left
                # unset, Jellyfin uses its own default subtitle, and a picture subtitle file next to the film
                # (.idx/.sub, .sup) can't be sent beside it: the original is refused, and the converted copy tries to
                # burn it in (a broken one makes the conversion fail).
                sub = -1
            # Jellyfin only takes the audio and subtitle choice for the media source the request names (a film's own
            # file: its item id).
            info_ = self.playback_info(jf_id, profile, audio, sub, start, max_bitrate=cap, media_source_id=jf_id, **kw)
            source = ((info_.get("MediaSources") or [{}])[0] or {}).get("Id")
            if not source or source == jf_id:
                return info_
            return self.playback_info(jf_id, profile, audio, sub, start, max_bitrate=cap, media_source_id=source, **kw)

        def not_playable(info_, ms_=None):
            code = (info_ or {}).get("ErrorCode") or "no media source"
            return NotPlayable(self._cannot_play_message(jf_id, ms_, code, device, original=original_only or copy_video_only))

        info = pinfo(audio_index, subtitle_index, start_seconds)
        media_sources = info.get("MediaSources") or []
        if info.get("ErrorCode") or not media_sources:
            raise not_playable(info)
        ms = media_sources[0]

        if copy_video_only and not original_only and requested_subtitle is not None and requested_subtitle >= 0:
            picked = next((t for t in extract_tracks(ms, jf_id, ms.get("Id") or jf_id)["subtitle_tracks"]
                           if t["index"] == requested_subtitle), None)
            if picked is not None and picked.get("kind") == "image":
                raise NotPlayable(PICTURE_SUBTITLE_MESSAGE, can_convert=True)

        default_subtitle_index = -1
        memory = (prefer or {}).get("memory") or {}
        source_row = sources[0].get("id")
        subs_off = nl_track_memory.is_off(memory.get("subtitle"))
        if prefer and (audio_index is None or subtitle_index is None):
            first = extract_tracks(ms, jf_id, ms.get("Id") or jf_id, embedded=original_only)
            want_audio, want_sub = audio_index, subtitle_index
            if audio_index is None:
                # The track chosen for this title last time, else the one in the preferred language.
                kept = nl_track_memory.recall(first["audio_tracks"], memory.get("audio"), source_row)
                pick = kept["index"] if kept else pick_audio_index(first["audio_tracks"], prefer.get("audio_lang"))
                if pick is not None and pick != ms.get("DefaultAudioStreamIndex"):
                    want_audio = pick
            kept_sub = nl_track_memory.recall(first["subtitle_tracks"], memory.get("subtitle"), source_row)
            if subtitle_index is None and not subs_off and (kept_sub or prefer.get("subtitles_on")):
                track = kept_sub or pick_subtitle_track(first["subtitle_tracks"], prefer.get("subtitle_lang"),
                                                        [a.get("language") for a in first["audio_tracks"]])
                if track is not None:
                    if track.get("kind") == "image":
                        if not original_only and not copy_video_only:
                            want_sub = track["index"]
                    else:
                        default_subtitle_index = track["index"]
            if want_audio != audio_index or want_sub != subtitle_index:
                audio_index, subtitle_index = want_audio, want_sub
                info = pinfo(audio_index, subtitle_index, start_seconds)
                media_sources = info.get("MediaSources") or []
                if info.get("ErrorCode") or not media_sources:
                    raise not_playable(info)
                ms = media_sources[0]

        # A non-default audio track or burned-in subtitles cannot come from the file itself:
        # make Jellyfin transcode (it still copies the video when the browser can take it).
        default_audio = ms.get("DefaultAudioStreamIndex")
        wants_other_audio = (
            audio_index is not None and default_audio is not None and audio_index != default_audio
        )
        wants_burn_in = subtitle_index is not None and subtitle_index >= 0
        if (wants_other_audio or wants_burn_in) and not ms.get("TranscodingUrl") and not original_only:
            info = pinfo(audio_index, subtitle_index, start_seconds, direct_play=False)
            media_sources = info.get("MediaSources") or []
            if info.get("ErrorCode") or not media_sources:
                raise not_playable(info)
            ms = media_sources[0]
            if not ms.get("TranscodingUrl") and not copy_video_only:
                info = pinfo(audio_index, subtitle_index, start_seconds, direct_play=False, direct_stream=False)
                media_sources = info.get("MediaSources") or []
                if info.get("ErrorCode") or not media_sources:
                    raise not_playable(info)
                ms = media_sources[0]

        session_id = info.get("PlaySessionId") or ""
        source_id = ms.get("Id") or jf_id
        transcoding_url = ms.get("TranscodingUrl")

        if copy_video_only and wants_other_audio and not transcoding_url:
            # The file itself carries only its default audio; another track needs Jellyfin to repackage the file.
            raise NotPlayable(
                self._cannot_play_message(jf_id, ms, "no stream with that audio track", device, original=True), can_convert=True
            )

        direct = bool(ms.get("SupportsDirectPlay") or (ms.get("SupportsDirectStream") and not transcoding_url))
        if original_only and not direct:
            reasons = nl_picture.transcode_reasons(transcoding_url)
            code = ", ".join(reasons) or "no stream offered"
            raise NotPlayable(self._cannot_play_message(jf_id, ms, code, device, original=True), can_convert=True)
        if copy_video_only and not direct:
            source_video = next((st.get("Codec") for st in (ms.get("MediaStreams") or []) if st.get("Type") == "Video"), None)
            if not (transcoding_url and video_is_copied(transcoding_url, source_video)):
                reasons = nl_picture.transcode_reasons(transcoding_url)
                code = ", ".join(reasons) or ("the video would be re-encoded" if transcoding_url else "no stream offered")
                raise NotPlayable(self._cannot_play_message(jf_id, ms, code, device, original=True), can_convert=True)

        if direct:
            play_method = "DirectPlay" if ms.get("SupportsDirectPlay") else "DirectStream"
            url = proxy_url(
                f"Videos/{jf_id}/stream?static=true&MediaSourceId={source_id}&PlaySessionId={session_id}"
            )
            kind = "file"
        elif transcoding_url:
            play_method = "DirectStream" if ms.get("SupportsDirectStream") else "Transcode"
            url = proxy_url(original_picture_playlist(transcoding_url) if copy_video_only else transcoding_url)
            kind = "hls"
        else:
            raise NotPlayable(self._cannot_play_message(jf_id, ms, "no stream offered", device))

        tracks = extract_tracks(ms, jf_id, source_id, embedded=original_only)
        if audio_index is not None:
            selected_audio = audio_index
        elif default_audio is not None:
            selected_audio = default_audio
        else:
            defaults = [t["index"] for t in tracks["audio_tracks"] if t["is_default"]]
            selected_audio = defaults[0] if defaults else (
                tracks["audio_tracks"][0]["index"] if tracks["audio_tracks"] else None
            )

        if original_only and default_subtitle_index < 0 and prefer and not subs_off:
            forced = forced_subtitle_index(tracks, selected_audio, prefer.get("subtitle_lang") or prefer.get("audio_lang"))
            if forced is not None:
                default_subtitle_index = forced

        details = self.item_details(jf_id)
        user_data = details.get("UserData") or {}
        resume_ticks = user_data.get("PlaybackPositionTicks") or 0
        title = item.get("title")
        episode = None
        if details.get("Type") == "Episode":
            title = details.get("SeriesName") or title
            episode = {
                "season": details.get("ParentIndexNumber"),
                "episode": details.get("IndexNumber"),
                "name": details.get("Name"),
            }

        ticks = ms.get("RunTimeTicks")
        video_codec = next(
            (st.get("Codec") for st in (ms.get("MediaStreams") or []) if st.get("Type") == "Video"), None
        )
        formats = nl_picture.formats_of(ms, selected_audio)
        conversion = nl_picture.describe_conversion(
            play_method, nl_picture.transcode_reasons(transcoding_url), formats, device, cap_kbps=max_kbps
        )
        bitrate = ms.get("Bitrate")
        audio_order = None
        if original_only:
            order = [t["index"] for t in tracks["audio_tracks"]]
            audio_order = order.index(selected_audio) if selected_audio in order else None
        return {
            "audio_codec": formats["audio_codec"],
            "conversion": conversion,
            "quality": {
                "applied_kbps": int(max_kbps) if max_kbps else None,
                "source_kbps": int(bitrate / 1000) if isinstance(bitrate, (int, float)) and bitrate > 0 else None,
            },
            "url": url,
            "kind": kind,
            "play_method": play_method,
            "play_session_id": session_id,
            "media_source_id": source_id,
            "jellyfin_id": jf_id,
            "container": ms.get("Container"),
            "video_codec": video_codec,
            "duration_seconds": (ticks / _TICKS) if ticks else None,
            "title": title,
            "episode": episode,
            "audio_index": selected_audio,
            **({"audio_order": audio_order} if original_only else {}),
            "subtitle_index": subtitle_index if subtitle_index is not None else -1,
            "default_subtitle_index": default_subtitle_index,
            "resume_seconds": resume_ticks / _TICKS,
            "played": bool(user_data.get("Played")),
            **tracks,
        }
