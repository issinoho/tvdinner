"""Playback engine wrapper around libmpv (via python-mpv).

Kept as a thin wrapper so a future GUI can reuse the same Player class and
embed mpv's video output into a widget by passing wid= through mpv_options,
instead of letting it open its own top-level window as it does today.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import tempfile
import threading
import time
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

import mpv
from PIL import Image, ImageChops

from tvdinner.memstats import available_ram_bytes, total_ram_bytes
from tvdinner.redact import redact_resource_url

logger = logging.getLogger(__name__)

if sys.platform == "win32":
    DEFAULT_RECORDINGS_DIR = Path(os.environ.get("USERPROFILE", Path.home())) / "Videos" / "tvdinner"
else:
    DEFAULT_RECORDINGS_DIR = Path.home() / "Videos" / "tvdinner"

if sys.platform == "win32":
    from ctypes import wintypes

    # mpv's win32 video-output backend always registers its window under
    # this class name (video/out/w32_common.c) -- there's no mpv property
    # that hands back the output window's handle (window-id is for
    # *embedding* mpv into a foreign window, the opposite direction), so
    # matching on this is the only way to find it from outside.
    _MPV_WINDOW_CLASS = "mpv"
    _VK_MENU = 0x12  # Alt
    _KEYEVENTF_KEYUP = 0x2

    def _find_own_window(class_name: str) -> int | None:
        """First top-level window in this process matching `class_name`."""
        pid = os.getpid()
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_proc(hwnd, _lparam):
            owner_pid = wintypes.DWORD()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
            if owner_pid.value != pid:
                return True
            buf = ctypes.create_unicode_buffer(256)
            ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
            if buf.value == class_name:
                found.append(hwnd)
                return False
            return True

        ctypes.windll.user32.EnumWindows(_enum_proc, 0)
        return found[0] if found else None

    def _force_foreground_window(hwnd: int) -> None:
        """Windows silently ignores SetForegroundWindow from a process that
        isn't already foreground -- and unlike most Linux window managers
        under X11, Windows doesn't auto-focus a newly created window for a
        background process, so mpv's own window opens while the console
        tvdinner was launched from keeps keyboard focus. The documented
        exception is a process that has generated recent input itself;
        synthesizing a harmless Alt keypress first satisfies that check.
        This is the standard workaround (see SetForegroundWindow's "Remarks"
        in the Win32 API docs)."""
        ctypes.windll.user32.keybd_event(_VK_MENU, 0, 0, 0)
        ctypes.windll.user32.keybd_event(_VK_MENU, 0, _KEYEVENTF_KEYUP, 0)
        ctypes.windll.user32.SetForegroundWindow(hwnd)

DEFAULT_LIVE_BUFFER_MINUTES = 10.0

# Bounds how long mpv will wait on a stalled network read before giving up
# and firing the end-file/ERROR event that cli.py's automatic-reconnect
# handler listens for -- without this, a connection that stops sending
# bytes (as opposed to one that's cleanly refused/rejected) can sit in
# mpv's internal buffering state indefinitely and never surface as an
# error at all, silently defeating reconnection.
_NETWORK_TIMEOUT_SECONDS = 15

# ffmpeg/lavf-level reconnection for the http(s) stream backend IPTV feeds
# use -- lets mpv itself recover from brief mid-stream network blips inside
# a single connection, without ever generating the end-file/ERROR event
# cli.py's reconnect handler reacts to. Complementary to, not a replacement
# for, that app-level handler: this only covers blips mpv's own stream
# layer can ride out; a server that's genuinely down still ends up
# exhausting this and reaching end-file/ERROR as before. reconnect_delay_max
# caps ffmpeg's own internal backoff for that -- confirmed live that without
# capping it, ffmpeg's default (120s) silently stacks underneath cli.py's
# own retry schedule, since mpv doesn't fire end-file/ERROR until ffmpeg
# gives up first, making a "dead server" take minutes to surface instead of
# cli.py's intended ~1 minute of backoff.
#
# Deliberately excludes reconnect_at_eof: confirmed live against a real
# HLS stream (AES-128-encrypted segments via a "crypto+https://" URL) that
# it causes a silent, permanent hang -- no window ever appears, no
# end-file/ERROR event ever fires, playback position never advances again,
# with no recovery even after 60+ seconds. reconnect_at_eof tells ffmpeg to
# treat a stream reaching EOF as an error needing reconnection, which is
# right for one genuinely continuous live connection but wrong for HLS:
# each segment is its own discrete HTTP download that's *supposed* to hit
# EOF normally once it finishes, and HLS -- not a single unbroken
# connection -- is how the large majority of real-world IPTV streams are
# actually delivered. reconnect_streamed/reconnect_on_network_error/
# reconnect_delay_max were each individually confirmed live to work
# correctly against that same stream with no such hang.
_STREAM_RECONNECT_OPTS = "reconnect_streamed=1,reconnect_on_network_error=1,reconnect_delay_max=2"

# mpv's own internal log (network/demuxer/ffmpeg messages -- TLS handshake
# failures, HTTP status codes, DNS errors, stalled-read warnings, lavf's own
# reconnect attempts) is otherwise invisible to us: without forwarding it,
# a stream that stalls or fails deep inside mpv/ffmpeg only ever surfaces
# here as an opaque 'end-file/ERROR' event (or, worse, nothing at all for
# as long as _STREAM_RECONNECT_OPTS's own reconnect attempts keep retrying
# under the hood), making a slow-dying stream indistinguishable from a
# genuine app hang. "info" is the threshold requested *from mpv* (mirrors
# roughly what mpv's own terminal output shows by default); the mapping
# below then re-levels each message for our logger, so "warn"/"error" still
# stand out and root's default INFO level (see log.py) doesn't get flooded
# with per-frame "v"/"debug"/"trace" chatter.
_MPV_LOG_REQUEST_LEVEL = "info"
_MPV_LOG_LEVEL_TO_PYTHON = {
    "fatal": logging.CRITICAL,
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "info": logging.INFO,
    "v": logging.DEBUG,
    "debug": logging.DEBUG,
    "trace": logging.DEBUG,
}
# See _on_mpv_log -- dropped outright rather than leveled, since it's
# ffmpeg's own per-NAL-unit chatter, not a per-message log line meant
# for a human.
_DOLBY_VISION_RPU_WARNING = "Multiple Dolby Vision RPUs found in one AU. Skipping previous."

# mpv has no direct time-based buffer option -- these are byte sizes,
# generously assuming up to ~13 Mbps so `minutes` of real IPTV playback
# (almost always lower bitrate) comfortably fits. Confirmed empirically
# (not just from the docs) that pausing keeps mpv's demuxer cache filling
# in the background and resuming continues from the paused position
# rather than jumping to the live edge -- that behavior is what actually
# makes "pause live TV, then rewind/resume" work; cli.py's own pause
# timer is what precisely enforces the `minutes` limit, regardless of
# how accurate this byte estimate turns out to be for a given stream.
_LIVE_BUFFER_BYTES_PER_MINUTE = 100 * 1024 * 1024
_LIVE_BUFFER_FORWARD_HEADROOM_BYTES = 200 * 1024 * 1024
_LIVE_BUFFER_BACK_RESERVE_BYTES = 100 * 1024 * 1024
# The whole cache may use at most 1/12 of physical RAM, but a cap below
# 256MB would leave too little to be worth having.
_LIVE_BUFFER_RAM_DIVISOR = 12
_LIVE_BUFFER_MIN_CAP_BYTES = 256 * 1024 * 1024
# It may also use at most 1/4 of the RAM that is available, counting what
# the cache already holds. This floor is lower: when other programs have
# used up the machine, a short rewind beats being OOM-killed.
_LIVE_BUFFER_AVAILABLE_DIVISOR = 4
_LIVE_BUFFER_LOW_MEMORY_BYTES = 128 * 1024 * 1024
# Smaller changes than this aren't worth resizing a running cache for.
_LIVE_BUFFER_RESIZE_STEP_BYTES = 32 * 1024 * 1024

# How long to keep the real stderr fd redirected *after* each file-loaded
# event (see _suppress_hwdec_probe_stderr) -- the dlopen probing itself is
# near-instant, but it doesn't happen when the redirect for that file is put
# in place, it happens once mpv actually starts decoding that file's first
# frame, which for a live network stream can trail the start of loading by
# much more than a couple of seconds (confirmed live: a slow-starting stream
# competing for bandwidth with a large simultaneous EPG download pushed it
# well past an earlier fixed post-construction timer). This is just a safety
# buffer past that event, not the primary wait.
_HWDEC_PROBE_STDERR_POST_LOAD_SECONDS = 2.0

# Ceiling on how long to keep stderr redirected if a given file never
# actually loads (e.g. a stream that never connects) -- past this, restore
# unconditionally so a dead stream doesn't leave the terminal silently
# redirected indefinitely.
_HWDEC_PROBE_STDERR_MAX_SUPPRESS_SECONDS = 20.0


def live_buffer_mpv_options(
    minutes: float, total_ram: int | None = None, available_ram: int | None = None
) -> dict:
    """mpv options sizing the demuxer cache to hold `minutes` of buffered
    live playback, for Player(**live_buffer_mpv_options(...)).

    mpv's two limits add up: the cache can reach max_bytes +
    max_back_bytes. Giving each the whole budget let the default reach
    2.2GB, so one budget is split between them instead. Most goes to the
    forward side, which is what fills while paused; mpv lends whatever the
    forward side isn't using to the back side (demuxer-donate-buffer, on
    by default), so watching live still gets nearly all of it for rewind.
    The back side must stay non-zero or mpv won't lend it anything.

    The budget is also capped to a share of physical RAM and of the RAM
    available now (`total_ram`/`available_ram`, detected when not given),
    so on a small or busy machine a high-bitrate stream holds fewer than
    `minutes`. Player.resize_live_buffer keeps it current afterwards."""
    if total_ram is None:
        total_ram = total_ram_bytes()
    if available_ram is None:
        available_ram = available_ram_bytes()
    budget = round(minutes * _LIVE_BUFFER_BYTES_PER_MINUTE) + _LIVE_BUFFER_FORWARD_HEADROOM_BYTES
    if total_ram:
        budget = min(budget, max(total_ram // _LIVE_BUFFER_RAM_DIVISOR, _LIVE_BUFFER_MIN_CAP_BYTES))
    if available_ram is not None:
        budget = min(budget, max(available_ram // _LIVE_BUFFER_AVAILABLE_DIVISOR, _LIVE_BUFFER_LOW_MEMORY_BYTES))
    back_bytes = min(_LIVE_BUFFER_BACK_RESERVE_BYTES, budget // 4)
    return {
        "demuxer_max_back_bytes": back_bytes,
        "demuxer_max_bytes": budget - back_bytes,
        "demuxer_donate_buffer": "yes",
        "demuxer_seekable_cache": "yes",
    }


@dataclass
class RecordingFile:
    path: Path
    label: str
    recorded_at: datetime  # naive local time -- matches cli.recording_filename's datetime.now()
    size_bytes: int


def list_recordings(directory: Path) -> list[RecordingFile]:
    """Previously saved recordings (see cli.recording_filename for the
    '<label>_<timestamp>.ts' naming this parses back), newest first. Any
    ".ts" file that doesn't match tvdinner's own naming pattern is skipped
    silently -- the directory may hold other things a user put there. A
    missing directory just means no recordings yet, not an error."""
    if not directory.is_dir():
        return []

    recordings = []
    for path in directory.glob("*.ts"):
        label, sep, timestamp_str = path.stem.rpartition("_")
        if not sep:
            continue
        try:
            recorded_at = datetime.strptime(timestamp_str, "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        try:
            size_bytes = path.stat().st_size
        except OSError:
            continue
        recordings.append(RecordingFile(path=path, label=label, recorded_at=recorded_at, size_bytes=size_bytes))

    recordings.sort(key=lambda r: r.recorded_at, reverse=True)
    return recordings


def capture_video_thumbnail(
    source: str | Path, *, seek_seconds: float = 5.0, timeout_seconds: float = 15.0
) -> bytes | None:
    """Grab a single JPEG-encoded frame from `source` a few seconds in,
    via a short-lived, windowless mpv instance using the vo=image driver.
    Reuses libmpv -- already a hard requirement -- rather than shelling
    out to a standalone mpv/ffmpeg CLI binary, which isn't guaranteed to
    exist on every platform tvdinner ships to: the Windows build bundles
    only libmpv-2.dll, not a full mpv.exe (see windows/tvdinner_entry.py
    and .github/workflows/release.yml's libmpv download step).

    `source` is just handed to mpv's own play() as a string either way,
    so this works identically for a local recording's path (the
    original, still only, use -- see overlay.py's history/recordings
    browser thumbnail support) and a remote stream URL (a Plex VOD
    item's own resolved, token-authenticated play URL -- see overlay.py's
    chapter-thumbnail fallback), which is why `source` is typed
    `str | Path` rather than `Path`.

    Returns None on any failure -- missing/corrupt file, timeout, no
    frame produced -- rather than raising, so a thumbnail generation
    failure never surfaces as anything worse than a placeholder image to
    whatever's calling this. Confirmed live that both a wait_for_playback
    timeout and a missing input file return/raise promptly rather than
    hanging, so this is safe to call from a background thread without
    its own extra watchdog."""
    with tempfile.TemporaryDirectory(prefix="tvdinner-thumb-") as tmpdir:
        player = mpv.MPV(
            vo="image",
            vo_image_outdir=tmpdir,
            vo_image_format="jpg",
            frames=1,
            start=seek_seconds,
            really_quiet=True,
        )
        try:
            player.play(str(source))
            player.wait_for_playback(timeout=timeout_seconds)
        except Exception as exc:
            # redact_resource_url: `source` can be a Plex stream URL,
            # which carries a live ?X-Plex-Token=... -- see redact.py.
            logger.warning("Could not capture thumbnail for %s: %s", redact_resource_url(str(source)), exc)
        finally:
            player.terminate()

        produced = sorted(Path(tmpdir).glob("*.jpg"))
        if not produced:
            return None
        return produced[0].read_bytes()

# The same python-mpv key-binding race documented on Player.wait_for_playback
# (unregister_key_binding deleting a handler entry while an in-flight keypress
# for that binding is still being dispatched) can also surface here: mpv.py's
# own event loop (_loop/_enqueue_exceptions) catches the resulting KeyError,
# logs this warning, and moves on to the next event -- it's already fully
# non-fatal (confirmed by reading mpv.py: the dispatch loop continues
# normally), so this only suppresses an alarming-looking but harmless
# traceback. The message pattern is specific to stale key-binding dispatch
# (missing dict keys for this race always look like 'py_kb_<hex>'), so a
# genuine error in unrelated event-loop code would still surface normally.
warnings.filterwarnings(
    "ignore",
    message=r"Unhandled exception on python-mpv event loop: 'py_kb_",
    category=RuntimeWarning,
)


_UHD_HEIGHT = 2160

# Picture-in-picture: scale relative to the video's native resolution
# (mpv's window-scale, not a fixed pixel size), and a corner position 10px
# in from the screen's right/bottom edge (mpv --geometry's "-x-y" anchors
# to the far edge -- see `man mpv`).
_PIP_WINDOW_SCALE = 0.25
_PIP_GEOMETRY = "-10-10"


@dataclass
class TrackInfo:
    """One entry from mpv's own track-list -- every audio/subtitle track
    the demuxer found, not just whichever is currently selected (that
    one's own summary is still StreamInfo.audio_codec/audio_channels
    above, kept as-is since it's what the compact quality badges use).
    `language` is mpv's own raw track-list `lang` tag, uppercased (e.g.
    "ENG") -- no ISO-639 code-to-name table exists in this codebase, and
    adding one (or a new dependency) is out of proportion here; None when
    absent or "und" (undetermined -- common in practice, not worth
    showing as literal text). `channels` is audio-only, None for a
    subtitle entry."""

    language: str | None
    codec: str | None
    channels: str | None
    selected: bool


@dataclass
class StreamInfo:
    """Current video/audio stream quality, for the OSD's quality badges
    and the 'i' overlay's technical-details section. Any field can be
    None/empty -- mpv may not have probed that part of the stream yet
    (e.g. right after a channel switch), the stream may not have that
    track at all (e.g. an audio-only stream has no resolution), or (for
    video_bitrate specifically) the source just doesn't provide a usable
    estimate -- confirmed live that this stays None for a real local
    file's entire playback, unlike audio_bitrate which reliably
    populates from the track's own demuxed bitrate."""

    resolution: str | None = None  # e.g. "1080p", "4K"
    video_codec: str | None = None  # e.g. "H.264"
    fps: str | None = None  # e.g. "29.97fps"
    hdr: str | None = None  # e.g. "HDR10", "HDR10+", "Dolby Vision", "HLG"
    audio_codec: str | None = None  # e.g. "AAC"
    audio_channels: str | None = None  # e.g. "Stereo", "5.1"
    container: str | None = None  # e.g. "MP4", "MKV"
    video_bitrate: str | None = None  # e.g. "8.2 Mbps" -- often unavailable, see class docstring
    audio_bitrate: str | None = None  # e.g. "128 kbps"
    audio_tracks: list[TrackInfo] = field(default_factory=list)
    subtitle_tracks: list[TrackInfo] = field(default_factory=list)


def _hdr_label(video_params: dict) -> str | None:
    """The OSD's HDR quality badge text, from mpv's video-params. Dolby
    Vision and HDR10+ both use the same "pq" (SMPTE ST 2084) transfer
    function as static HDR10 -- gamma alone can't tell them apart, so
    this checks two more specific signals, in order:
      - Dolby Vision: mpv reports colormatrix as the literal string
        "dolbyvision" instead of a normal YCbCr matrix name whenever DV
        metadata is present (confirmed live against a real DV profile
        8.1 stream).
      - HDR10+: video-params/scene-max-r (also -g/-b, checking one is
        enough) is only ever populated from real SMPTE ST2094-40
        dynamic metadata, per mpv's own manual -- unlike max-pq-y/
        avg-pq-y, which are mpv's own per-frame peak-detection stats
        and get populated for *any* PQ content regardless of whether
        the source actually carries dynamic metadata, so those can't
        be used as the signal.
    Anything else with a "pq" transfer is plain static HDR10; "hlg" is
    HLG; anything else isn't HDR at all.
    """
    gamma = video_params.get("gamma")
    if gamma == "hlg":
        return "HLG"
    if gamma != "pq":
        return None
    if video_params.get("colormatrix") == "dolbyvision":
        return "Dolby Vision"
    if video_params.get("scene-max-r") is not None:
        return "HDR10+"
    return "HDR10"


def _short_codec_name(raw: str | None) -> str | None:
    # mpv's codec properties are verbose/descriptive, e.g.
    # "H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10" or "AAC (Advanced Audio
    # Coding)" -- badges just want the short name at the front of either.
    if not raw:
        return None
    return raw.split(" / ")[0].split(" (")[0].strip() or None


def _format_fps(fps: float) -> str | None:
    if not fps:
        return None
    text = f"{fps:.2f}".rstrip("0").rstrip(".")
    return f"{text}fps"


def _format_channels(channels: str | None) -> str | None:
    if not channels:
        return None
    # mpv reports layouts like "stereo", "mono", "5.1" -- numeric layouts
    # (already display-ready) are left alone, word ones get capitalized.
    return channels if channels[0].isdigit() else channels.capitalize()


# mpv's file-format property is ffmpeg's own comma-separated list of every
# short name that could match the container (confirmed live: a plain MP4
# file reports "mov,mp4,m4a,3gp,3g2,mj2"), not a single display-ready
# name -- these are the common cases worth a friendlier label; anything
# else falls back to just the first name in that list, uppercased.
_CONTAINER_FRIENDLY_NAMES = {
    "mov,mp4,m4a,3gp,3g2,mj2": "MP4",
    "matroska,webm": "MKV",
    "mpegts": "MPEG-TS",
    "hls,applehttp": "HLS",
    "avi": "AVI",
    "asf": "ASF",
}


def _format_container(file_format: str | None) -> str | None:
    if not file_format:
        return None
    return _CONTAINER_FRIENDLY_NAMES.get(file_format) or file_format.split(",")[0].upper()


def _format_bitrate(bits_per_second: float | None) -> str | None:
    if not bits_per_second:
        return None
    if bits_per_second >= 1_000_000:
        return f"{bits_per_second / 1_000_000:.1f} Mbps"
    return f"{round(bits_per_second / 1000)} kbps"


def _track_infos(track_list: list[dict] | None, track_type: str) -> list[TrackInfo]:
    """Every entry of `track_type` ("audio" or "sub") from mpv's own
    track-list -- see TrackInfo's own docstring for why `language` is a
    raw uppercased tag rather than a resolved name.

    `codec-desc` (the verbose form _short_codec_name expects, e.g. "AAC
    (Advanced Audio Coding)") is confirmed live to only ever be populated
    for the one currently-selected/decoding track of a given type --
    every other track only carries the bare `codec` field (e.g. "aac"),
    which needs its own uppercase rather than _short_codec_name's
    splitting logic (nothing to split on), or a second audio/subtitle
    track would show in a visibly different case than the first."""
    tracks = []
    for track in track_list or []:
        if track.get("type") != track_type:
            continue
        lang = track.get("lang")
        codec_desc = track.get("codec-desc")
        codec = _short_codec_name(codec_desc) if codec_desc else None
        if codec is None and track.get("codec"):
            codec = track["codec"].upper()
        tracks.append(
            TrackInfo(
                language=lang.upper() if lang and lang != "und" else None,
                codec=codec,
                channels=_format_channels(track.get("demux-channels")) if track_type == "audio" else None,
                selected=bool(track.get("selected")),
            )
        )
    return tracks


def _to_premultiplied_bgra(image: Image.Image) -> bytes:
    """mpv's overlay-add command requires raw BGRA bytes with premultiplied
    alpha (see `man mpv` overlay-add): each color component must already be
    scaled by alpha/255."""
    rgba = image.convert("RGBA")
    r, g, b, a = rgba.split()
    premultiplied = Image.merge("RGBA", (ImageChops.multiply(b, a), ImageChops.multiply(g, a), ImageChops.multiply(r, a), a))
    return premultiplied.tobytes()


class StallTracker:
    """Detects a live stream whose playback position has stopped moving.

    Some upstream glitches never surface as an mpv error: confirmed live on
    a Pluto TV channel (via FastChannels) that the stream's timestamps can
    jump and then loop, leaving mpv frozen on a black screen indefinitely
    with no end-file event -- so the normal reconnect-on-error path never
    runs. A fresh connection recovered straight away. Feed it the current
    position every few seconds; it reports True once the position has sat
    still for `threshold` seconds, then starts counting afresh.

    None (not loaded yet / nothing playing) or `paused=True` resets the
    count -- a stream still connecting is the error path's job, and a
    paused live channel is meant to stand still.

    After it reports a stall, `played_before_stall` says whether the
    stream had actually been playing (its position moved forward) before
    it froze -- i.e. the connection itself works -- as opposed to a stream
    that never got going."""

    def __init__(self, threshold: float) -> None:
        self.threshold = threshold
        self.played_before_stall = False
        self._last_position: float | None = None
        self._still_since: float | None = None
        self._advanced = False

    def update(self, position: float | None, now: float, paused: bool = False) -> bool:
        if position is None or paused:
            self.reset()
            return False
        if self._last_position is None or abs(position - self._last_position) > 0.1:
            # -1.0 is Player.stall_position's "loaded, no position yet";
            # moving off that isn't playback.
            if self._last_position is not None and self._last_position >= 0 and position > self._last_position:
                self._advanced = True
            self._last_position = position
            self._still_since = now
            return False
        if now - self._still_since >= self.threshold:
            self.played_before_stall = self._advanced
            self.reset()
            return True
        return False

    def reset(self) -> None:
        self._last_position = None
        self._still_since = None
        self._advanced = False


class _TerminationGuardedMPV:
    """Wraps a long-lived mpv.MPV so nothing can reach libmpv once
    terminate() has started -- every attribute read, attribute write and
    method call goes through one lock and a `closed` flag.

    Why: python-mpv's terminate() sets `self.handle = None` and then
    destroys it, but none of its accessors check for that -- a later
    `command()` or property read passes NULL (or, mid-destroy, a freed
    pointer) straight into libmpv, which segfaults the whole process
    instead of raising. Confirmed from two real core dumps: 2026-11-13
    (mpv_get_property, on an event thread) and 2026-11-21
    (mpv_command_node, on a plain Python thread ~2s after cli.py logged
    "Shutting down", i.e. after player.quit() had returned). cli.py has
    dozens of Timer/Thread call sites that can still be mid-flight at
    shutdown (the overlay hide timer, logo/EPG/TMDB fetches that redraw
    on completion, ...), and Timer.cancel() can't stop a callback that
    has already started, so this closes the hole at the one place every
    one of them goes through rather than at each call site.

    terminate() takes the lock only long enough to set `closed` -- so any
    call already inside libmpv finishes first, and none can start after
    -- and then destroys the handle *outside* the lock: python-mpv's
    terminate() joins the event thread, and an event callback blocked on
    this lock would otherwise deadlock it. After that, reads return None
    (mpv's own "unknown" value, which every Player accessor already
    tolerates), and writes and calls are no-ops, each logged so a future
    report shows which thread was still running.

    wait_for_playback/core_shutdown bypass the lock: they only wait on
    python-mpv's own futures/flags (never the handle) and block for the
    whole session, which would otherwise starve every other thread."""

    _UNLOCKED = frozenset({"wait_for_playback", "core_shutdown"})

    def __init__(self, raw: "mpv.MPV") -> None:
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_lock", threading.RLock())
        object.__setattr__(self, "_closed", False)

    def _log_dropped(self, what: str) -> None:
        logger.info("Ignored mpv %s after shutdown (thread %s)", what, threading.current_thread().name)

    def _dropped_call(self, name: str):
        def dropped(*_args, **_kwargs):
            self._log_dropped(f"call {name}()")

        return dropped

    def __getattr__(self, name: str):
        if name in self._UNLOCKED:
            if name == "core_shutdown" and self._closed:
                return True
            return getattr(self._raw, name)
        with self._lock:
            if self._closed:
                # A python-mpv method (command, show_text, ...) is a class
                # attribute; an mpv property only resolves through the
                # instance's __getattr__, which is what reads the handle.
                # So the class alone says which this is, without touching
                # libmpv -- and a method has to come back as something
                # callable, or the caller's call raises TypeError instead.
                if callable(getattr(type(self._raw), name, None)):
                    return self._dropped_call(name)
                self._log_dropped(f"read of {name!r}")
                return None
            value = getattr(self._raw, name)
        if not callable(value):
            return value

        def guarded_call(*args, **kwargs):
            with self._lock:
                if self._closed:
                    self._log_dropped(f"call {name}()")
                    return None
                return value(*args, **kwargs)

        return guarded_call

    def __setattr__(self, name: str, value) -> None:
        with self._lock:
            if self._closed:
                self._log_dropped(f"write of {name!r}")
                return
            setattr(self._raw, name, value)

    def terminate(self) -> None:
        with self._lock:
            if self._closed:
                return
            object.__setattr__(self, "_closed", True)
        self._raw.terminate()


class Player:
    def __init__(self, **mpv_options):
        options = {
            "input_default_bindings": True,
            "input_vo_keyboard": True,
            "osc": True,
            # Without this, a channel whose stream fails to open (dead
            # server, 403, etc.) leaves mpv with no video track and thus no
            # window at all -- and with no window, mpv can't receive any
            # more keypresses, silently stranding the app with no way to
            # pick another channel. Keeping the window up regardless of
            # whether anything is actually playing keeps input alive.
            "force_window": True,
            "network_timeout": _NETWORK_TIMEOUT_SECONDS,
            "stream_lavf_o": _STREAM_RECONNECT_OPTS,
            # libmpv defaults to software decoding and a fast/basic scaler
            # unless told otherwise -- unlike the standalone mpv binary, it
            # doesn't auto-load the user's own mpv.conf, so these are the
            # only place either setting can come from. auto-safe enables
            # hardware decoding only where mpv itself considers it safe
            # (falling back to software otherwise), and gpu-hq is mpv's own
            # bundled high-quality-scaling profile (ewa_lanczos, sigmoid
            # upscaling, debanding, etc.).
            "hwdec": "auto-safe",
            "profile": "gpu-hq",
        }
        if sys.platform.startswith("linux"):
            # Prefer X11 (via XWayland where needed) over native Wayland.
            # mpv draws no client-side decorations of its own and relies
            # entirely on the compositor for them under Wayland; compositors
            # that don't support server-side decorations (e.g. GNOME/Mutter)
            # leave the window completely borderless. Mutter (and most other
            # window managers) decorate XWayland clients normally, so this
            # restores a standard title bar/border. Falls back to Wayland/
            # auto if no X11 display is available at all. These context
            # names don't exist on non-Linux builds of libmpv at all --
            # passing them there is a hard mpv_set_option_string() error,
            # not a graceful skip, so this is Linux-only.
            options["gpu_context"] = "x11egl,x11vk,wayland,waylandvk,auto"
        options.update(mpv_options)
        self._mpv = _TerminationGuardedMPV(
            mpv.MPV(log_handler=self._on_mpv_log, loglevel=_MPV_LOG_REQUEST_LEVEL, **options)
        )
        # Keys currently carrying one of our own bindings (see is_key_bound).
        self._bound_keys: set[str] = set()
        logger.info("mpv initialized (version=%s)", self._mpv.mpv_version)

        if sys.platform != "win32":
            self._suppress_hwdec_probe_stderr()

        # Whether the current file has got as far as file-loaded -- see
        # stall_position. Deliberately not cleared on end-file, so a live
        # stream that just ends (no error) still reads as stalled.
        self._file_loaded = False

        @self._mpv.event_callback("start-file")
        def _mark_loading(_event):
            self._file_loaded = False

        @self._mpv.event_callback("file-loaded")
        def _mark_loaded(_event):
            self._file_loaded = True

        if sys.platform == "win32":
            # Without this, tvdinner's own keybindings (?, g, etc. -- all
            # registered against mpv's video-output window) silently do
            # nothing until the user manually clicks that window, because it
            # never receives OS keyboard focus on open (see
            # _force_foreground_window). Only needs doing once: after the
            # window has focus for the first time, it keeps it like any
            # other window until something else steals it.
            self._focus_grabbed = False

            @self._mpv.event_callback("file-loaded")
            def _grab_window_focus(_event):
                if self._focus_grabbed:
                    return
                hwnd = _find_own_window(_MPV_WINDOW_CLASS)
                if hwnd:
                    self._focus_grabbed = True
                    _force_foreground_window(hwnd)

    def _on_mpv_log(self, level: str, prefix: str, text: str) -> None:
        if prefix == "ffmpeg/video" and _DOLBY_VISION_RPU_WARNING in text:
            # ffmpeg's own HEVC parser logs this once per duplicate RPU
            # NAL unit it finds within a single access unit -- confirmed
            # live against a real 4K Dolby Vision file (Mission:
            # Impossible - The Final Reckoning) that this fires dozens of
            # times a second right at playback start and has no bearing
            # on actual decode correctness (video/HDR played back fine
            # regardless): ffmpeg already recovers by discarding the
            # stale RPU, this is purely informational. Dropped outright
            # rather than downgraded to debug, same as the py_kb_ event-
            # loop warning above -- at hundreds of lines per session it
            # would otherwise drown out everything else in the log file.
            return
        logger.log(_MPV_LOG_LEVEL_TO_PYTHON.get(level, logging.INFO), "mpv[%s] %s", prefix, text.rstrip())

    def _suppress_hwdec_probe_stderr(self) -> None:
        """hwdec=auto-safe makes mpv probe every hardware-decode backend
        compiled into ffmpeg on first use, and on a machine missing the
        proprietary NVIDIA stack, two of those probes (CUDA's and VDPAU's
        own dlopen wrappers) print straight to the process's real stderr
        fd via a bare fprintf -- confirmed live that neither line ever
        reaches _on_mpv_log or the log file, so there's no way to catch or
        re-level them from Python's logging side; the only way to keep
        them off the terminal is redirecting the fd itself. Harmless
        either way (playback falls back to software decoding without
        issue), but alarming to see unprompted on every launch.

        Redirecting fd 2 wholesale also silently ate cli.py's own
        `print(..., file=sys.stderr)` progress messages (e.g. "Loading EPG
        data...") when they landed inside the same window -- confirmed
        live. `sys.stderr` is CPython's io wrapper *around* fd 2 at
        startup, not a separate channel, so redirecting the fd redirects
        both. Fixed by giving Python's own sys.stderr a fresh duplicate fd
        that stays connected to the real terminal for the duration, and
        only swinging the raw, numbered fd 2 (what native code's fprintf
        always targets directly, bypassing Python's io layer entirely) at
        /dev/null.

        An earlier version of this only redirected once, around the very
        first file, on the assumption that ffmpeg caches a failed hwdec
        probe for the rest of the process. Confirmed live that's false (at
        least on some ffmpeg/driver combinations): a plain channel switch,
        long after the first file's redirect had already been restored,
        re-triggered the exact same raw CUDA/VDPAU probe lines. So this now
        re-arms on every file, via a persistent `start-file` handler,
        rather than running once from Player() construction -- `start-file`
        fires before mpv begins loading that entry, comfortably ahead of
        the probe. Restoration is tied to that same file's `file-loaded`
        event (plus a short buffer), not a fixed delay, since the probe
        fires once mpv actually starts decoding, which for a live network
        stream can trail the start of loading by much more than a couple
        of seconds (confirmed live: a slow-starting stream competing for
        bandwidth with a large simultaneous EPG download pushed it well
        past a flat post-construction timer this used to use).
        _HWDEC_PROBE_STDERR_MAX_SUPPRESS_SECONDS is a per-file ceiling in
        case a given file never loads at all, so a dead stream doesn't
        leave the terminal silently redirected indefinitely.

        `_generation` guards against two redirect cycles racing each other
        when a new file starts loading before the previous one's restore
        has run (e.g. a fast reconnect): each redirect claims the next
        generation number, and a restore callback only acts if that number
        is still the active one, so a late callback from a superseded
        cycle can't tear down a newer cycle's redirect out from under it."""
        state = {"redirected": False, "generation": 0, "fd2_restore_copy": None, "original_stderr": None}

        def _redirect() -> int:
            if state["redirected"]:
                return state["generation"]
            try:
                devnull_fd = os.open(os.devnull, os.O_WRONLY)
                fd2_restore_copy = os.dup(2)
                python_stderr_copy = os.dup(2)
            except OSError:
                return state["generation"]
            try:
                os.dup2(devnull_fd, 2)
            except OSError:
                os.close(devnull_fd)
                os.close(fd2_restore_copy)
                os.close(python_stderr_copy)
                return state["generation"]
            os.close(devnull_fd)

            state["original_stderr"] = sys.stderr
            sys.stderr = os.fdopen(python_stderr_copy, "w", closefd=True)
            state["fd2_restore_copy"] = fd2_restore_copy
            state["redirected"] = True
            state["generation"] += 1
            return state["generation"]

        def _restore(generation: int) -> None:
            if not state["redirected"] or generation != state["generation"]:
                return
            state["redirected"] = False
            try:
                sys.stderr.close()
            except OSError:
                pass
            sys.stderr = state["original_stderr"]
            try:
                os.dup2(state["fd2_restore_copy"], 2)
                os.close(state["fd2_restore_copy"])
            except OSError:
                pass

        def _on_start_file(_event=None) -> None:
            generation = _redirect()
            fallback_timer = threading.Timer(_HWDEC_PROBE_STDERR_MAX_SUPPRESS_SECONDS, _restore, args=(generation,))
            fallback_timer.daemon = True
            fallback_timer.start()

        def _on_file_loaded(_event=None) -> None:
            generation = state["generation"]
            post_load_timer = threading.Timer(_HWDEC_PROBE_STDERR_POST_LOAD_SECONDS, _restore, args=(generation,))
            post_load_timer.daemon = True
            post_load_timer.start()

        self._mpv.event_callback("start-file")(_on_start_file)
        self._mpv.event_callback("file-loaded")(_on_file_loaded)

    def play(self, url: str, title: str | None = None, start: float | None = None) -> None:
        if title:
            self._mpv.title = title
        if start:
            # A per-file 'start' option on the loadfile command itself,
            # rather than seeking after the fact -- avoids a race with
            # mpv not having loaded the file yet right after play().
            self._mpv.loadfile(url, start=str(start))
        else:
            self._mpv.play(url)

    def cache_stats(self) -> dict[str, int]:
        """mpv's demuxer cache right now, for the periodic memory log line:
        total and forward bytes, and the number of cached ranges. Empty
        when nothing is open or mpv is shutting down."""
        try:
            state = self._mpv.demuxer_cache_state
        except Exception:
            return {}
        if not isinstance(state, dict):
            return {}
        return {
            "total": int(state.get("total-bytes") or 0),
            "forward": int(state.get("fw-bytes") or 0),
            "ranges": len(state.get("seekable-ranges") or ()),
        }

    def resize_live_buffer(self, minutes: float) -> int | None:
        """Re-size the demuxer cache for the RAM available now, since other
        programs can use up the machine hours into a session. mpv drops
        the oldest rewind data straight away when the limit shrinks.
        Returns the new budget in bytes, or None if it was left alone."""
        available = available_ram_bytes()
        if available is None:
            return None
        # The cache's own memory is ours to keep, so it counts as
        # available; otherwise a filling cache would shrink its own limit.
        options = live_buffer_mpv_options(minutes, available_ram=available + self.cache_stats().get("total", 0))
        budget = options["demuxer_max_bytes"] + options["demuxer_max_back_bytes"]
        forward, back = self._mpv.demuxer_max_bytes, self._mpv.demuxer_max_back_bytes
        if forward is None or back is None:  # mpv has shut down
            return None
        current = forward + back
        if abs(budget - current) < _LIVE_BUFFER_RESIZE_STEP_BYTES:
            return None
        self._mpv.demuxer_max_back_bytes = options["demuxer_max_back_bytes"]
        self._mpv.demuxer_max_bytes = options["demuxer_max_bytes"]
        return budget

    def set_video_aspect(self, ratio: str | None) -> None:
        """Override the video's display aspect ratio (e.g. '4:3', '16:9',
        '2.35:1'). Pass None to restore automatic detection from the
        container/stream (mpv's video-aspect-override=no)."""
        self._mpv.video_aspect_override = "no" if ratio is None else ratio

    @property
    def has_subtitle_track(self) -> bool:
        """Whether the current stream has at least one subtitle track --
        e.g. UK DVB broadcasts commonly carry one (dvb_subtitle), but mpv
        doesn't auto-select it (sid stays unset) the way it does for audio/
        video, so there's nothing to show until something explicitly picks
        one (see set_subtitles_enabled)."""
        return any(track.get("type") == "sub" for track in (self._mpv.track_list or []))

    @property
    def subtitles_enabled(self) -> bool:
        return bool(self._mpv.sub_visibility) and self._mpv.sid not in (False, None, "no")

    def set_subtitles_enabled(self, enabled: bool) -> None:
        """Turn subtitles on/off. Enabling selects a subtitle track only if
        nothing is already selected -- so toggling off and back on doesn't
        lose a track the user (or mpv's own cycle-sub key, 'j' by default
        and left alone here) had already picked. Prefers an English-tagged
        track over track_list's own order when picking -- confirmed live
        (a YouTube video with Arabic captions listed first) that track_list
        order is source-defined, not a language ranking, so picking
        blindly-first surfaces whatever language the source happened to
        list first rather than a sensible default. Falls back to the
        actual first subtitle track if none is tagged English (or none are
        tagged at all). Picks the track by its explicit id -- confirmed
        live that setting mpv's sid property to the "auto" pseudo-value
        (which does work as a startup default via --sid=auto) is a no-op
        at runtime through this property interface."""
        if enabled and self._mpv.sid in (False, None, "no"):
            subs = [track for track in (self._mpv.track_list or []) if track.get("type") == "sub"]
            first_sub = next(
                (track for track in subs if str(track.get("lang") or "").lower() in ("en", "eng")), None
            ) or (subs[0] if subs else None)
            if first_sub is not None:
                self._mpv.sid = first_sub["id"]
        self._mpv.sub_visibility = enabled

    def set_picture_in_picture(self, enabled: bool) -> None:
        """Toggle a small, always-on-top, borderless corner window, using
        mpv's own ontop/border/window-scale/geometry properties -- the same
        kind of direct property toggle set_video_aspect uses for aspect
        ratio. Disabling restores a normal, bordered, non-topmost window at
        the video's native size -- any fullscreen state from before
        enabling PiP is deliberately not restored (tried once; the window
        manager would report fullscreen=True but never actually hand
        keyboard focus back to the window, leaving every keybinding
        unresponsive until quit -- windowed is at least reliably usable).

        Window *position* relies on the window manager honoring mpv's
        --geometry request, which some Wayland compositors ignore for
        security/UX reasons (they, not the client, own window placement) --
        the window will still shrink and stay on top even if it doesn't
        actually relocate."""
        self._mpv.fullscreen = False
        self._mpv.ontop = enabled
        self._mpv.border = not enabled
        self._mpv.window_scale = _PIP_WINDOW_SCALE if enabled else 1.0
        self._mpv.geometry = _PIP_GEOMETRY if enabled else ""

    def start_recording(self, path: str) -> None:
        """Start dumping the current stream's raw incoming bytes to `path`
        (mpv's stream-record) -- a straight copy in whatever container/codec
        the source stream already uses, not a re-encode or re-mux."""
        self._mpv.stream_record = path

    def stop_recording(self) -> None:
        """Stop any recording started by start_recording()."""
        self._mpv.stream_record = ""

    @property
    def is_recording(self) -> bool:
        return bool(self._mpv.stream_record)

    def seek_to(self, seconds: float) -> None:
        """Jump directly to an absolute position in the current file --
        used for chapter-skip (see cli.py's UP/DOWN rewiring for a VOD
        item with chapters), distinct from play()'s own `start` option,
        which only applies at load time, before mpv has anything loaded
        yet. Swallows mpv.ShutdownError the same way playback_position()
        does -- a keypress landing right as playback ends/quits is
        equally "nothing to seek in", not a real error."""
        try:
            self._mpv.seek(seconds, reference="absolute", precision="exact")
        except mpv.ShutdownError:
            pass

    def playback_position(self) -> tuple[float, float] | None:
        """Current playback position and total duration, in seconds -- for
        the recording-playback overlay's progress bar (a live channel has
        no fixed duration, so this is only meaningful for local file
        playback). None if either isn't known yet (e.g. immediately after
        play(), before mpv has probed the file) -- or if mpv's core has
        already shut down (e.g. the user just quit via its own default
        'q'), which is equally "not available", not a real error worth
        surfacing to a caller like cli.py's shutdown cleanup."""
        try:
            position, duration = self._mpv.time_pos, self._mpv.duration
        except mpv.ShutdownError:
            return None
        if position is None or duration is None:
            return None
        return (position, duration)

    @property
    def stall_position(self) -> float | None:
        """The playback position as StallTracker should see it: mpv's
        time-pos, or None while the current file is still loading (not a
        stall -- slow Pluto starts take ~17s). Once the file has loaded,
        a missing time-pos is reported as a fixed -1.0 so it counts as
        "not moving": confirmed live that after a reconnect onto a stream
        that then froze, time-pos stayed None indefinitely, which would
        otherwise look like "still loading" forever."""
        try:
            position = self._mpv.time_pos
        except mpv.ShutdownError:
            return None
        if position is None and self._file_loaded:
            return -1.0
        return position

    @property
    def is_paused(self) -> bool:
        # Guards mpv.ShutdownError the same way playback_position() does --
        # confirmed live that _playback_position_autosave_loop's periodic
        # timer can fire this right as mpv's core is torn down mid-quit
        # (a real Plex session's log showed the resulting traceback), which
        # is an expected race on shutdown, not a real error. False is as
        # good a "paused" answer as any for a player that's already gone.
        try:
            return bool(self._mpv.pause)
        except mpv.ShutdownError:
            return False

    def set_paused(self, paused: bool) -> None:
        """Pause or resume playback. For a live channel (with a generously
        sized demuxer cache -- see live_buffer_mpv_options), pausing keeps
        buffering in the background rather than stalling the connection,
        and resuming continues from the paused position instead of
        jumping to the live edge -- this is what actually implements
        'pause live TV, then rewind/resume'."""
        self._mpv.pause = paused

    def osd_size(self) -> tuple[int, int] | None:
        """The current on-screen render size (i.e. the window/OSD size that
        overlay-add positions and scales against) -- not the decoded video's
        raw resolution, which stays fixed even as the window is resized.
        None if not yet known (e.g. immediately after play(), before mpv has
        connected to the stream)."""
        width, height = self._mpv.osd_width, self._mpv.osd_height
        return (width, height) if width and height else None

    def stream_info(self) -> StreamInfo | None:
        """Current video/audio stream quality (resolution, codecs, fps,
        HDR, channel layout, container, bitrates, and every audio/
        subtitle track mpv found) for the OSD's quality badges and the
        'i' overlay's technical-details section. None if mpv hasn't
        probed either track yet at all (e.g. immediately after play(),
        before the demuxer has connected)."""
        video_params = self._mpv.video_params
        audio_params = self._mpv.audio_params
        if video_params is None and audio_params is None:
            return None

        resolution = hdr = None
        if video_params:
            height = video_params.get("dh") or video_params.get("h")
            if height:
                resolution = "4K" if height >= _UHD_HEIGHT else f"{height}p"
            hdr = _hdr_label(video_params)

        track_list = self._mpv.track_list

        return StreamInfo(
            resolution=resolution,
            video_codec=_short_codec_name(self._mpv.video_codec),
            fps=_format_fps(self._mpv.container_fps),
            hdr=hdr,
            audio_codec=_short_codec_name(self._mpv.audio_codec),
            audio_channels=_format_channels(audio_params.get("channels") if audio_params else None),
            container=_format_container(self._mpv.file_format),
            video_bitrate=_format_bitrate(self._mpv.video_bitrate),
            audio_bitrate=_format_bitrate(self._mpv.audio_bitrate),
            audio_tracks=_track_infos(track_list, "audio"),
            subtitle_tracks=_track_infos(track_list, "sub"),
        )

    def on_resize(self, callback: Callable[[], None]) -> None:
        """Run `callback` whenever the window/OSD is resized."""
        def handler(_name, _value):
            callback()

        self._mpv.observe_property("osd-width", handler)
        self._mpv.observe_property("osd-height", handler)

    def show_text(self, text: str, duration_ms: int = 5000) -> None:
        """Overlay text on the video output (mpv's OSD)."""
        self._mpv.show_text(text, str(duration_ms))

    def show_overlay(self, image: Image.Image, x: int = 0, y: int = 0, overlay_id: int = 0) -> None:
        """Composite an RGBA image onto the video output at (x, y). Calling
        again with the same overlay_id replaces it.

        The pixels are handed over by memory address (overlay-add's `&`
        form), which mpv copies synchronously. This used to go through a
        temp file, so a full /tmp -- or one over its per-user tmpfs quota
        -- crashed the whole app just for opening a browser.

        Deliberately calls the raw `overlay-add` command with every
        numeric argument stringified, rather than python-mpv's own
        overlay_add() convenience wrapper (which passes them as native
        Python ints/node values). Confirmed live: for the Plex browser's
        'i'-key "selected item" details popup specifically, the wrapper's
        int-typed call reported success (no exception, no mpv-side error)
        but silently composited nothing -- while an otherwise-identical
        `overlay-add` with every argument passed as a string, sent either
        via this same ctypes command() call or via a completely separate
        raw IPC connection, rendered correctly in that exact same
        situation. Root cause not fully understood (nothing else in this
        app that already called the old int-typed wrapper -- the Plex
        browser panel itself, its item-menu popup -- was ever observed to
        fail the same way), but the string-argument form is confirmed
        reliable everywhere it's been tested, so this applies it
        unconditionally rather than only for the one call site that
        exposed the bug."""
        data = _to_premultiplied_bgra(image)
        width, height = image.size
        # `data` stays referenced until command() returns, and mpv has copied
        # it by then, so the address can't dangle.
        address = ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p).value
        self._mpv.command(
            "overlay-add", str(overlay_id), str(x), str(y), f"&{address}", "0", "bgra", str(width), str(height), str(width * 4)
        )

    def clear_overlay(self, overlay_id: int = 0) -> None:
        self._mpv.command("overlay-remove", str(overlay_id))

    def on_key_press(self, keydef: str, callback: Callable[[], None]) -> None:
        """Run `callback` whenever `keydef` is pressed in the mpv window."""
        self._mpv.on_key_press(keydef)(callback)
        self._bound_keys.add(keydef)

    def is_key_bound(self, keydef: str) -> bool:
        """Whether `keydef` currently has one of our own bindings (from
        on_key_press or on_key_press_or_hold, not yet unbind_key'd), as
        opposed to falling through to mpv's own default for it."""
        return keydef in self._bound_keys

    def synthesize_key_press(self, keydef: str) -> None:
        """Inject `keydef` into mpv's own input dispatch, exactly as if it
        had actually been pressed -- whatever's currently bound to it
        (which changes constantly as views open/close throughout this
        app) fires exactly as it would for a real key press. Used to make
        one physical key a permanent alias for another that's bound and
        unbound all over cli.py (e.g. a remote's GO_BACK button aliasing
        ESC), without having to duplicate every single one of that key's
        binding sites."""
        self._mpv.command("keypress", keydef)

    def unbind_key(self, keydef: str) -> None:
        """Remove a previously registered on_key_press binding, restoring
        mpv's own default behavior for that key (e.g. LEFT/RIGHT seeking).
        Works the same regardless of whether the binding was made via
        on_key_press or on_key_press_or_hold -- both register under the
        same keydef-derived name internally."""
        self._bound_keys.discard(keydef)
        self._mpv.unregister_key_binding(keydef)

    def on_key_press_or_hold(
        self, keydef: str, on_press: Callable[[], None], on_hold: Callable[[], None], hold_seconds: float = 0.5
    ) -> None:
        """Like on_key_press, but distinguishes a quick tap from a
        press-and-hold: `on_press` fires if `keydef` is released within
        `hold_seconds`, `on_hold` fires if it's still held once that
        elapses -- never both. Confirmed live (see CLAUDE.md) against a
        real IR/BLE air-mouse remote that this is a genuine, reliable
        signal: a tap reports key-down immediately followed by key-up
        ~100ms later with no repeat events at all, while a real hold
        reports key-down, a stream of repeat events roughly every 25ms
        starting ~200ms in, then key-up only on actual release -- so
        `hold_seconds`'s default comfortably separates the two on real
        hardware without misfiring on an ordinary tap.

        Unlike on_key_press (built on python-mpv's own simplified
        on_key_press, which only ever sees a bare "pressed" event and
        has no notion of release at all), this goes through the lower-
        level key_binding API directly to get at key-up.

        Neither callback fires at all for a release with no matching
        press (state 'u' arriving with no prior 'd') -- confirmed live
        this can genuinely happen (a 'c' "logical cancellation" suffix
        on the up event, e.g. from a key binding elsewhere stealing
        focus mid-press), and firing on_press retroactively for it would
        be wrong at least as often as it'd be right.
        """
        pressed_at: list[float] = []

        @self._mpv.key_binding(keydef)
        def _handler(state, name=None, char=None, *_):
            if state[0] == "d":
                pressed_at[:] = [time.monotonic()]
            elif state[0] == "u" and pressed_at:
                held_for = time.monotonic() - pressed_at[0]
                pressed_at.clear()
                (on_hold if held_for >= hold_seconds else on_press)()

        self._bound_keys.add(keydef)

    def on_playback_error(self, callback: Callable[[], None]) -> None:
        """Run `callback` whenever the current file fails to open/play (e.g.
        an unreachable or rejected stream) -- an 'end-file' event with
        reason=error, as opposed to one generated by a normal channel switch
        or the end of a stream."""
        @self._mpv.event_callback("end-file")
        def _handler(event):
            if event.data.reason == mpv.MpvEventEndFile.ERROR:
                # cli.py's own "Playback error ... reconnecting" warning names
                # the channel but not the cause -- mpv's error code is the
                # coarse "why" (e.g. "loading failed", "nothing to play")
                # available immediately, without waiting on the log_handler
                # messages (see _on_mpv_log) that carry the finer-grained one.
                logger.warning("mpv end-file error: %s", mpv.ErrorCode.human_readable(event.data.error))
                callback()

    def on_playback_ended(self, callback: Callable[[], None]) -> None:
        """Run `callback` whenever the current file plays through to a real
        natural end -- the same 'end-file' event on_playback_error reads,
        just filtered on reason=EOF instead of reason=ERROR. Confirmed
        live that this reason is specific to an actual end-of-file: a
        channel/VOD switch (play() on a new URL) reports reason=STOP, and
        quit_playback() reports reason=QUIT, so this never fires for
        either -- only when there's genuinely nothing left to play.
        cli.py uses this to offer the next episode of a Plex show."""
        @self._mpv.event_callback("end-file")
        def _handler(event):
            if event.data.reason == mpv.MpvEventEndFile.EOF:
                callback()

    def on_playback_started(self, callback: Callable[[], None]) -> None:
        """Run `callback` whenever a file/stream has finished loading and
        begun playing -- mpv's 'file-loaded' event. cli.py uses this as the
        signal that an automatic reconnect attempt (see on_playback_error)
        actually succeeded, as opposed to just having been sent."""
        @self._mpv.event_callback("file-loaded")
        def _handler(_event):
            callback()

    def wait_for_playback(self) -> None:
        """Block until the user quits mpv (closes the window, presses q,
        etc.) -- not just until the current file/stream ends. python-mpv's
        own wait_for_playback() only waits for a single 'end-file' event,
        but switching channels via play() generates exactly that event for
        the *previous* stream, which would otherwise make this return (and
        the caller tear the whole player down) on every channel switch."""
        while not self._mpv.core_shutdown:
            try:
                self._mpv.wait_for_playback()
            except KeyError:
                # python-mpv race: unregister_key_binding() (unbind_key) can
                # delete a binding's handler entry while an in-flight
                # keypress for that same binding is still being dispatched
                # on mpv's event thread, which surfaces here as a KeyError.
                # It isn't a real end-of-playback event, so keep waiting.
                continue
            except mpv.ShutdownError:
                return

    def stop(self) -> None:
        """Unload whatever's currently playing and return mpv to its idle
        state (its own "Drop files or URLs to play here" placeholder) --
        unlike quit_playback()/quit() below, this does not exit mpv or
        tvdinner itself. Harmless to call when nothing is loaded."""
        self._mpv.command("stop")

    def quit_playback(self) -> None:
        """Ask mpv to shut down cleanly -- the same effect as its own
        default 'q' binding or the window's close button. Unlike quit()
        below (called once, from cli.py's own shutdown-cleanup path,
        only after wait_for_playback() has already returned), this is
        safe to call at any time, including from a key-binding callback
        while playback is still ongoing: going through mpv's own command
        dispatch to request the shutdown, rather than calling quit()'s
        mpv.terminate() directly from there, is what lets that request
        unblock wait_for_playback() on the caller's own thread normally
        and run cli.py's existing shutdown/cleanup path (save playback
        position, stop background threads, quit() itself) exactly as it
        already does for every other way of quitting."""
        self._mpv.command("quit")

    def quit(self) -> None:
        self._mpv.terminate()


class PlexThemePlayer:
    """A second, audio-only mpv instance dedicated to Plex show-theme
    playback while browsing (cli.py's Plex theme-music closures) -- kept
    fully separate from the main Player so its real start-file/end-file
    events never reach handle_playback_ended/Up Next/resume-position
    logic, none of which expect anything to be "really" playing while
    just browsing. vid=False: never opens a window. Deliberately no
    log_handler -- libmpv stays silent without one (the terminal output
    a bare `mpv` binary shows is a CLI-layer thing, not a libmpv
    default), which is exactly what's wanted for an expected, silent
    "this show has no theme" 404. Policy (when to play, for how long,
    the fade shape) deliberately isn't here -- it lives in cli.py, same
    split as everywhere else in this module between "how to drive mpv"
    and "when/why to"."""

    def __init__(self) -> None:
        self._mpv = _TerminationGuardedMPV(mpv.MPV(vid=False, loop_file="inf", volume=0))

    def play(self, url: str, volume: float) -> None:
        self._mpv.volume = volume
        self._mpv.play(url)

    @property
    def volume(self) -> float:
        return self._mpv.volume

    @volume.setter
    def volume(self, value: float) -> None:
        self._mpv.volume = value

    def stop(self) -> None:
        self._mpv.command("stop")

    def quit(self) -> None:
        self._mpv.terminate()
