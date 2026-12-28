"""
Exporter - frame-accurate video export built on the `smartcut` library.

smartcut does true smart-rendering: whole GOPs inside a keep-range are
stream-copied (fast, lossless), and only the partial GOPs at each cut
boundary are re-encoded.  Frame-accurate AND fast.

Audio: every track is passed through (copied) by default.  Some broadcast
streams carry a second audio track (e.g. described/visual-impaired) that
smartcut can't pass through into a .ts; if the full export fails we retry
with the primary track only, so a problematic secondary track never blocks
the export.  What survived is reported back.

Output:
  - "match" -> same container as the source: an .mkv source is written as
               Matroska (with chapters), an .mp4 as MP4, and anything else
               passes through as it is
  - "mkv"   -> Matroska, always with a chapter per kept segment
  - "mp4"   -> MP4, with the same chapters (cannot carry DVB subtitles;
               they are dropped)
  - ".ts" and "mkv" keep any DVB subtitle track, cut to match the video

Frame->time conversion uses smartcut's own scheme so cuts land exactly on the
requested frames.  Runs on a worker thread.
"""

import bisect
import os
import re
import shutil
import tempfile
import subprocess

from utils.proc import popen_progress, read_stderr, run_quick
# The same reader the Quick Stream Fix repair uses, and the same test for a
# placeholder name that Chalkline applies, so the three cannot drift apart.
from repair.stream_fix import _source_service
from repair.chalkline import _GENERIC_SERVICE
from media.pixfmt import for_output as pixfmt_for_output
import time
import logging
import json
from fractions import Fraction

from PySide6.QtCore import (
    QT_TRANSLATE_NOOP,
    QThread,
    Signal,
)

from utils.note_text import NoteText, counted
from smartcut.smart_cut import (
    smart_cut,
    make_cut_segments,
    make_adjusted_segment_times,
)
from smartcut.aspect_stamp import AspectStamp
from smartcut.media_container import MediaContainer
from smartcut.misc_data import (
    AudioExportInfo,
    AudioExportSettings,
)
# Some of these are not used here but are imported from here elsewhere
# (ExportCancelled, _audio_frame_count, _audio_track_info, the subtitle
# names and notes, and the dev tests' audio repair and .ts finishing
# functions).
from export.frame_check import lost_frames
from export.audio_checks import (
    _audio_census_ok,
    _audio_codecs,
    _audio_frame_count,
    _audio_stream_decodes,
    _dominant_audio_profile,
    _ffmpeg_audio_meta_args,
    _has_audio,
    _source_audio_meta,
    _usable_audio_tracks,
)
from export.audio_rebuild import (
    _NOTE_AUDIO_PATCHED,
    _audio_codec_names,
    _audio_needs_rebuild,
    _audio_stream_indexes,
    _audio_track_info,
    _audio_track_starts,
    _graft_one_track_audio,
    _graft_source_audio,
    _rebuild_audio_from_source,
    _reencode_cut_audio_to_aac,
    _relax_ts_audio_via_mkvmerge,
    _repair_audio_configs,
    _source_start_seconds,
    _ts_audio_config_varies,
    _verify_audio_sync,
)
from export.chapters import (
    _jump_between,
    _marks_in_output,
    _write_ffmetadata_chapters,
    _write_mkv_chapters,
)
from export.mkvmerge import (
    _have_mkvmerge,
    _mkvmerge_exe,
    _mkvpropedit_exe,
    MKVMERGE_PROBE,
)
from export.mp4_clock import mp4_clock_args
from export.running import (
    _Cancelled,
    _container_seconds,
    _is_matroska,
    _run_cancellable,
    _safe_remove,
    DEEP_PROBE,
    ExportCancelled,
    ExportError,
)
from export.sub_flags import subtitle_flags
from export.subtitles import (
    _NOTE_SUBS_LOST,
    _NOTE_SUBS_UNCOPYABLE,
    _SUBTITLE_NAMES,
    _TELETEXT_SUBTITLE_TYPES,
    _TEXT_SUBTITLE_CODECS,
    _carry_text_subtitles,
    _note_mkv_teletext,
    _subtitle_codecs,
    _video_start_seconds,
    describe_subtitle_tracks,
    probe_subtitle_tracks,
    TS_SUBTITLE_CODECS,
)
from export.text_subs import CARRIED_CODECS as _CARRIED_TEXT_SUBS
from export.ts_finish import (
    _drop_empty_audio,
    _finalise_ts_audio_meta,
    _pad_tiny_ts,
    _TS_MIN_PACKETS,
    _TS_NULL_PACKET,
    _unwritable_audio_streams,
)


logger = logging.getLogger(__name__)


def _fmt_tc(secs, fps=25.0):
    """Format seconds as HH:MM:SS.ff (ff = frames within the second)."""
    if secs is None or secs < 0:
        return "??:??:??.??"
    whole = int(secs)
    frames = int(round((secs - whole) * fps))
    h, rem = divmod(whole, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}.{frames:02d}"


def _fmt_frames(n, fps):
    """Frame count as HH:MM:SS.ff, worked exactly as the scene list does
    (utils.timecode.frame_to_timecode), so the log's table reads the same as
    the list on screen.  Local because that function follows the frame rate
    the editor last loaded, which a batch export never sets."""
    rate = max(1, int(round(float(fps or 25))))
    n = max(0, int(n))
    secs, ff = divmod(n, rate)
    return "%02d:%02d:%02d.%02d" % (secs // 3600, (secs // 60) % 60,
                                    secs % 60, ff)


def _fmt_seconds(secs, fps):
    """Seconds as HH:MM:SS.ff, with a frame part that rounds up to a whole
    second carried into the seconds rather than printed as .25."""
    rate = max(1, int(round(float(fps or 25))))
    whole = int(max(0.0, float(secs)))
    ff = int(round((float(secs) - whole) * rate))
    if ff >= rate:
        whole += 1
        ff = 0
    return "%02d:%02d:%02d.%02d" % (whole // 3600, (whole // 60) % 60,
                                    whole % 60, ff)


def _scene_table(keep_ranges, segment_durations, fps):
    """One row per kept scene - start, end and duration as the scene list
    shows them, and where the scene starts in the saved video (the Info
    panel's Splice).  That last figure is the running total of the scenes'
    real durations, the same numbers the chapter marks are placed from, so
    the log, the chapters and the saved file agree.  Asked for 2026-11-13."""
    rows = []
    at = 0.0
    for (a, b), dur in zip(keep_ranges, segment_durations):
        rows.append((_fmt_frames(a, fps), _fmt_frames(b, fps),
                     _fmt_frames(b - a + 1, fps), _fmt_seconds(at, fps)))
        at += dur
    return rows


def _log_source_details(source_path):
    """Log the source's video/audio stream properties, VideoReDo-style, so the
    log records exactly what was fed in (codec, scan type, channels, etc.)."""
    try:
        raw = run_quick(
            [
                "ffprobe", "-hide_banner", "-loglevel", "error",
                "-show_streams", "-show_format", "-of", "json",
                source_path,
            ],
            capture_output=True, text=True, errors="replace",
        ).stdout
        data = json.loads(raw)
    except Exception:
        logger.exception("Could not probe source details")
        return

    fmt = data.get("format", {}) or {}
    logger.info(
        "Source: %s | container=%s, duration=%ss, bitrate=%s bps",
        os.path.basename(source_path),
        fmt.get("format_name", "?"),
        fmt.get("duration", "?"),
        fmt.get("bit_rate", "?"),
    )

    for stream in data.get("streams", []):
        kind = stream.get("codec_type")
        if kind == "video":
            logger.info(
                "  video: codec=%s, profile=%s, %sx%s, fps=%s, scan=%s, "
                "bitrate=%s bps",
                stream.get("codec_name", "?"),
                stream.get("profile", "?"),
                stream.get("width", "?"),
                stream.get("height", "?"),
                stream.get("r_frame_rate", "?"),
                stream.get("field_order", "?"),
                stream.get("bit_rate", "?"),
            )
        elif kind == "audio":
            tags = stream.get("tags", {}) or {}
            logger.info(
                "  audio: codec=%s, channels=%s, sample_rate=%s, lang=%s",
                stream.get("codec_name", "?"),
                stream.get("channels", "?"),
                stream.get("sample_rate", "?"),
                tags.get("language", "?"),
            )


def frame_to_time(source, frame_num, end_frame=False):
    if frame_num == -1:
        return source.duration
    if end_frame:
        frame_num += 1
    if frame_num >= len(source.video_frame_times):
        return source.duration
    return source.video_frame_times[frame_num] - source.start_time


def _native_frame_mapper(source, frame_index):
    """Map a FrameIndex frame number to smartcut's coded-picture index.

    Returns (to_native, collapsed).  For a field-coded (PAFF) source the
    FrameIndex is collapsed to one entry per displayable frame while smartcut
    counts every coded picture, so the two disagree; for a progressive source
    the mapping is the identity.

    Shared by the segment builder and the post-export length check so the two
    cannot drift apart: if they disagreed, every export of a field-coded
    recording would be reported as the wrong length.
    """
    num, den = frame_index.time_base
    vft = source.video_frame_times
    n_native = len(vft)
    collapsed = n_native != frame_index.frame_count

    def to_native(f):
        if not collapsed:
            return f
        target = Fraction(int(frame_index.pts[f]) * int(num), int(den))
        i = bisect.bisect_left(vft, target)
        if i >= n_native:
            return n_native - 1
        if i > 0 and (target - vft[i - 1]) <= (vft[i] - target):
            return i - 1
        return i

    return to_native, collapsed


def _tag_seconds(text):
    """'00:02:10.040000000' (Matroska's DURATION tag) as seconds, or None."""
    try:
        h, m, sec = str(text).split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except (ValueError, AttributeError):
        return None


def _output_duration_seconds(path):
    """Length of a finished output's picture and sound, or 0.0.

    From the video and audio streams only.  The container's own duration
    runs to the end of the LAST thing in it, and a subtitle is shown for a
    while after it starts: a DVD rip cut to .mkv measured 132.55 s against
    130.04 s of picture and sound, because the final subtitle began at 129.64 s
    and stays up for 2.9 s - and the summary reported "output ~2.5s longer
    than the edit", a fault that was not there.  Falls back to the container's
    duration when the streams do not say (some do not).
    """
    try:
        out = run_quick(
            ["ffprobe", "-hide_banner", "-loglevel", "error",
             "-show_entries",
             "stream=codec_type,start_time,duration:stream_tags=DURATION",
             "-show_entries", "format=start_time", "-of", "json", path],
            capture_output=True, text=True, errors="replace").stdout
        info = json.loads(out)
        origin = float(info.get("format", {}).get("start_time") or 0.0)
        ends = []
        for st in info.get("streams", []):
            if st.get("codec_type") not in ("video", "audio"):
                continue
            dur = st.get("duration")
            dur = float(dur) if dur not in (None, "N/A") else _tag_seconds(
                (st.get("tags") or {}).get("DURATION"))
            if dur is None:
                continue
            start = float(st.get("start_time") or origin)
            ends.append(start + dur - origin)
        if ends:
            return max(ends)
    except Exception:
        pass
    try:
        out = run_quick(
            [
                "ffprobe", "-hide_banner", "-loglevel", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True, text=True, errors="replace",
        ).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def _source_clock_jumps(source):
    """Leaps in the source's clock, as (seconds into the recording, amount).

    A broadcast recording's timestamps can leap hours forward in the middle of
    a programme with no pictures missing - two Channel 4 HD recordings jumped
    6h34m around twenty minutes in.  smartcut closes such a gap as it cuts
    (see find_clock_jumps); this reports the same jumps on the timeline the
    segments here use, so the log and the chapter positions can close it too.
    """
    try:
        from smartcut.smart_cut import find_clock_jumps
        origin = source.start_time
        return [
            (float(split - origin), float(amount))
            for split, amount in find_clock_jumps(source)
        ]
    except Exception:
        logger.debug("Clock-jump scan failed; assuming none", exc_info=True)
        return []


def ranges_to_segments(source, keep_ranges, frame_index=None):
    """Convert kept frame ranges to (start_time, end_time) segments.

    The frame numbers in keep_ranges are indices into Snipwright's FrameIndex.
    For field-coded (PAFF) sources that index is COLLAPSED to one entry per
    displayable frame, so it has fewer entries than the file has coded
    pictures.  smartcut's own frame list (source.video_frame_times) counts every
    coded picture, so looking a collapsed frame number up in it lands on the
    wrong picture and compresses every cut (a 29:09 keep becomes ~20:11).

    When we have the FrameIndex, map each collapsed frame to the native coded
    picture at the same PTS and then use smartcut's own frame_to_time(), so it
    receives the identical Fraction-typed times it expects.  For progressive
    sources the index isn't collapsed and the mapping is the identity, so this
    is a true no-op for those files.
    """
    if frame_index is None:
        return [
            (frame_to_time(source, a), frame_to_time(source, b, True))
            for a, b in keep_ranges
        ]

    # keep_ranges index Snipwright's FrameIndex.  For field-coded (PAFF) sources
    # that index is COLLAPSED to one entry per displayable frame, so it has
    # fewer entries than smartcut's own frame list (which counts every coded
    # picture).  Indexing smartcut's list with a collapsed number lands on the
    # wrong picture and compresses every cut (29:09 -> ~20:11).
    #
    # So map each collapsed frame to the native coded picture at the SAME PTS,
    # then defer to frame_to_time() exactly as the uncollapsed path does - that
    # hands smartcut the identical Fraction-typed times it expects, so its
    # copy-vs-reencode decisions are unchanged.  When the index wasn't collapsed
    # (len matches), the mapping is the identity and this is a true no-op.
    to_native, _collapsed = _native_frame_mapper(source, frame_index)

    # A scene ends where the next whole frame starts.  It used to end at the
    # coded picture after the last kept frame's first one - but where that
    # frame is a pair of fields, that picture is its own second field, half
    # a frame on.  The scene came out half a frame short, and every scene
    # after it was placed half a frame earlier: twice over on an ITV1 HD
    # recording whose scenes ended inside runs of field pairs (2026-12-26).
    # After the index's last frame, the end of the recording, as before.
    def end_time(b):
        if b + 1 >= frame_index.frame_count:
            return source.duration
        return frame_to_time(source, to_native(b + 1))

    return [
        (frame_to_time(source, to_native(a)), end_time(b))
        for a, b in keep_ranges
    ]


def _empty_audio_tracks(source_path):
    """How many audio streams the source declares but never usefully carries.

    A broadcaster can register an audio PID that is transmitted with no sample
    rate or channel count - a phantom track.  Nothing is lost by skipping one,
    so it shouldn't be reported like missing main audio.

    Judged exactly as _usable_audio_tracks() judges them - PyAV, opened as the
    cutter opens the file, and a track without parameters counts as empty
    only if it does not decode either.  This used a deep ffprobe, whose
    numbering and verdicts can differ from the cutter's; its comment said it
    matched _usable_audio_tracks long after that had moved to PyAV, and the
    two could disagree about the very track being reported (code scan,
    2026-11-13).
    """
    import av
    from smartcut.open_options import SOURCE_OPEN_OPTIONS
    try:
        with av.open(source_path, options=SOURCE_OPEN_OPTIONS) as container:
            streams = [(s.index,
                        int(getattr(s.codec_context, "channels", 0) or 0),
                        int(s.codec_context.sample_rate or 0))
                       for s in container.streams.audio]
    except Exception:
        return 0
    return sum(1 for sidx, channels, rate in streams
               if (channels <= 0 or rate <= 0)
               and not _audio_stream_decodes(source_path, sidx))


def _audio_tracks_silent_in_ranges(source_path, segments):
    """Which audio tracks carry nothing in the parts of the recording kept.

    `_empty_audio_tracks` above catches a PID the broadcaster registered but
    never transmitted.  This catches the commoner case: a track that is real,
    and carries audio somewhere in the recording, but has nothing in the
    sections the user actually kept.  Audio description is typically like this
    - transmitted for a few seconds of one programme and silent for the rest of
    a three-hour capture.

    Losing such a track costs the viewer nothing, so it should not be reported
    in the same terms as losing audio that was really there.  Returns the
    audio-relative indices (a:0, a:1 …) of tracks with no packets in range.
    """
    if not segments:
        return []
    try:
        import av
        from smartcut.open_options import SOURCE_OPEN_OPTIONS
    except Exception:
        return []

    # The kept scenes' own times on the source's clock (the segments handed
    # to the cutter), not frame numbers over fps: after a leap in a
    # recording's clock, frame arithmetic put the windows hours away from
    # the packets, and a real audio track could be reported as having
    # nothing in the kept scenes (code scan, 2026-11-13).
    wanted = [(float(t0), float(t1)) for t0, t1 in segments]
    silent = []
    try:
        container = av.open(source_path, options=SOURCE_OPEN_OPTIONS)
    except Exception:
        return []
    try:
        # Packet timestamps are absolute; a broadcast capture can start hours
        # into the transport stream's clock, so measure from the container's
        # own start rather than from zero.
        base = (container.start_time or 0) / 1000000.0
        streams = list(container.streams.audio)
        if not streams:
            return []
        found = {i: False for i in range(len(streams))}
        for pos, stream in enumerate(streams):
            try:
                for packet in container.demux(stream):
                    if packet.pts is None:
                        continue
                    t = float(packet.pts * stream.time_base) - base
                    if any(a <= t <= b for a, b in wanted):
                        found[pos] = True
                        break
            except Exception:
                # Unreadable stream: say nothing rather than claim it is silent.
                found[pos] = True
            try:
                container.seek(0)
            except Exception:
                pass
        silent = [i for i, hit in found.items() if not hit]
    finally:
        try:
            container.close()
        except Exception:
            pass
    return silent


def _passthru_for_indices(n_audio, usable_indices):
    """Build a passthru output-track list keeping only usable_indices."""
    tracks = []
    for i in range(n_audio):
        if i in usable_indices:
            tracks.append(AudioExportSettings(codec="passthru"))
        else:
            tracks.append(None)
    return tracks


def _probe_output_extra(path):
    """Return (audio_frames, video_bitrate_bps) from the finished output.

    Uses ffprobe; returns (0, 0) on any failure so the dialog still shows.
    """
    audio_frames = 0
    video_bitrate = 0
    try:
        # Audio packet count of the first audio stream.
        out = subprocess.run(
            [
                "ffprobe", "-hide_banner", "-loglevel", "error",
                "-select_streams", "a:0",
                "-count_packets",
                "-show_entries", "stream=nb_read_packets",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True, text=True, errors="replace",
        ).stdout
        for line in out.splitlines():
            if line.strip().isdigit():
                audio_frames = int(line.strip())
                break
    except Exception:
        pass

    try:
        # Video bitrate: prefer stream bit_rate, else derive from size/duration.
        out = run_quick(
            [
                "ffprobe", "-hide_banner", "-loglevel", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=bit_rate",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True, text=True, errors="replace",
        ).stdout.strip()
        if out.isdigit():
            video_bitrate = int(out)
    except Exception:
        pass

    return audio_frames, video_bitrate


def _kept_frames_before_first_keyframe(frame_index, keep_ranges):
    """How many kept frames are shown before the source's first keyframe.

    Those cannot be decoded (see the length check in _export_ranges), so a
    shortfall of exactly that many frames is expected rather than a fault.
    0 whenever the index cannot say.
    """
    try:
        first_kf = frame_index.keyframe_pts[0]
        pts = frame_index.pts
        n = 0
        for a, b in keep_ranges:
            for f in range(max(0, a), min(b, len(pts) - 1) + 1):
                if pts[f] >= first_kf:
                    break
                n += 1
        return n
    except Exception:
        return 0


def _count_output_frames(path):
    """Count output video frames via ffprobe.

    Uses -count_packets (which counts demuxed packets without decoding) rather
    than -count_frames (which decodes every frame).  For a clean cut output the
    packet count equals the frame count, and packet counting is ~100x faster -
    counting frames on a 5-minute HD file decodes the whole thing and can take
    a minute or more, which is not acceptable as a post-export check.

    Returns 0 if unreadable.
    """
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return 0
    try:
        cmd = [
            "ffprobe", "-hide_banner", "-loglevel", "error",
            "-select_streams", "v:0",
            "-count_packets",
            "-show_entries", "stream=nb_read_packets",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path,
        ]
        out = subprocess.run(cmd, capture_output=True, text=True, errors="replace").stdout.strip()
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
        return 0
    except Exception:
        return 0


class _Progress:
    """Adapter for smartcut's progress.emit.

    smartcut first emits the total cut-segment count, then emits an
    incrementing done-count as each segment is written.  We translate that
    into a rich update for the UI: percent done, the current phase ("copy" or
    "encode"), and which scene (keep-range) is being processed.

    seg_info maps a cut-segment index -> (phase, scene_number).
    """

    def __init__(self, cb, seg_info, total_scenes):
        self._cb = cb
        self._seg_info = seg_info
        self._total_scenes = total_scenes
        self._total = None

    def emit(self, value):
        if self._cb is None:
            return

        if self._total is None:
            # First emit is the total number of cut segments.
            self._total = max(1, value)
            self._cb({
                "percent": 0,
                "phase": "copy",
                "scene": 1,
                "total_scenes": self._total_scenes,
            })
            return

        pct = int(round(100 * value / self._total))

        phase, scene = self._seg_info.get(value, ("copy", 1))

        self._cb({
            "percent": min(pct, 99),
            "phase": phase,
            "scene": scene,
            "total_scenes": self._total_scenes,
        })


class _Cancel:
    def __init__(self, is_cancelled):
        self._is_cancelled = is_cancelled

    @property
    def cancelled(self):
        return bool(self._is_cancelled())


def _build_seg_info(source, segments, keep_ranges, fps):
    """Map each cut-segment index to (phase, scene_number).

    phase is "encode" if that segment is re-encoded at a boundary, else
    "copy".  scene_number is which keep-range (1-based) the segment falls in,
    so the dialog can show "Scene 2 of 4" like VideoReDo.
    """
    try:
        adjusted = make_adjusted_segment_times(segments, source)
        cut_segments = make_cut_segments(source, adjusted, False)
    except Exception:
        return {}

    # Scene boundaries in seconds, to attribute each cut segment to a
    # keep-range.  keep_ranges are frame numbers, so a/fps is an offset from
    # the start of the stream - but a cut segment's start_time is on the
    # source's own timeline, which for a broadcast recording begins wherever
    # the transmission clock happened to be.  One Freeview recording started
    # at 51,305s, putting every segment past the last scene, so the whole
    # export was labelled "scene 5 of 5" in the log and the progress dialog.
    # Shift the spans onto the same timeline before comparing.
    #
    # And use the scenes' own source times (`segments`, on the same clock as
    # the cut segments) rather than frame numbers over fps: a recording whose
    # clock leaps forward mid-programme puts every cut segment after the leap
    # hours past a/fps, so a Tvheadend ITV2 recording logged "scene 1: 113,
    # scene 4: 1992" for four real scenes (2026-10-21).  A segment is given
    # to the scene it overlaps most - one straddling the leap has its middle
    # in the gap.
    # `segments` count from the recording's start; the cut segments are on
    # the source clock, which begins at start_time.
    base = float(getattr(source, "start_time", 0) or 0)
    scene_spans = [(base + float(t0), base + float(t1))
                   for t0, t1 in segments]
    if len(scene_spans) != len(keep_ranges):
        scene_spans = [(base + a / fps, base + (b + 1) / fps)
                       for a, b in keep_ranges]

    info = {}
    for i, cs in enumerate(cut_segments, start=1):
        phase = "encode" if cs.require_recode else "copy"

        c0, c1 = float(cs.start_time), float(cs.end_time)
        overlaps = [min(c1, s1) - max(c0, s0) for s0, s1 in scene_spans]
        best = max(range(len(overlaps)), key=lambda k: overlaps[k]) \
            if overlaps else 0
        if overlaps and overlaps[best] > 0:
            scene = best + 1
        else:
            # No overlap at all: the scene whose start is the latest one
            # not after this segment.
            scene = 1
            for s_i, (s0, _s1) in enumerate(scene_spans, start=1):
                if c0 >= s0:
                    scene = s_i

        info[i] = (phase, scene)

    return info


def _log_segment_plan(seg_info, total_scenes):
    """Log how the cut breaks down into stream-copied vs re-encoded segments.

    smart-cutting copies whole GOPs inside a keep-range (fast, lossless) and
    only re-encodes the partial GOPs at each cut boundary, so this is a useful
    record of how much of the output was copied vs re-encoded.
    """
    if not seg_info:
        logger.debug("Segment plan unavailable.")
        return

    copy_n = sum(1 for (ph, _s) in seg_info.values() if ph == "copy")
    enc_n = sum(1 for (ph, _s) in seg_info.values() if ph == "encode")

    logger.info(
        "Cut plan: %d segment(s) - %d copied, %d re-encoded, across "
        "%d scene(s)",
        len(seg_info), copy_n, enc_n, total_scenes,
    )

    # Per-scene breakdown at debug level.
    by_scene = {}
    for (phase, scene) in seg_info.values():
        counts = by_scene.setdefault(scene, [0, 0])
        counts[0 if phase == "copy" else 1] += 1

    for scene in sorted(by_scene):
        copied, encoded = by_scene[scene]
        logger.debug(
            "  scene %d: %d copied, %d re-encoded", scene, copied, encoded
        )

    # When verbose, list every individual cut-segment (the per-GOP detail) -
    # the closest analogue to the per-segment "noise" VideoReDo records.
    try:
        from utils.applog import is_verbose
        verbose = is_verbose()
    except Exception:
        verbose = False

    if verbose:
        for idx in sorted(seg_info):
            phase, scene = seg_info[idx]
            logger.debug(
                "  cut-segment %d: %s (scene %d)", idx, phase, scene
            )


def _call_smartcut(*args, **kwargs):
    """Call smartcut, capturing its (very chatty) stdout into the log at DEBUG
    when verbose logging is enabled; otherwise call it plainly.  When verbose,
    also raise smartcut's own log level so it emits its full diagnostics."""
    try:
        from utils.applog import is_verbose
        verbose = is_verbose()
    except Exception:
        verbose = False

    if not verbose:
        return smart_cut(*args, **kwargs)

    import io
    import contextlib

    kwargs["log_level"] = "debug"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = smart_cut(*args, **kwargs)
    for line in buf.getvalue().splitlines():
        if line.strip():
            logger.debug("smartcut: %s", line.rstrip())
    return result


def _video_settings(source_interlaced, aspect_stamp=None):
    """smartcut settings for a normal lossless cut.

    Mode and quality are smartcut's defaults; source_interlaced tells the
    boundary re-encoder to open in interlaced mode for 1080i/576i broadcasts,
    so the handful of re-encoded frames at each cut match the copied stream
    instead of being coded progressive (which players would show with combing
    on motion until the copy resumes).
    """
    from smartcut.video_cutter import VideoSettings
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    return VideoSettings(VideoExportMode.SMARTCUT, VideoExportQuality.NORMAL,
                         source_interlaced=source_interlaced,
                         aspect_stamp=aspect_stamp)


def _run_smartcut(source_path, out_path, segments, n_audio, keep_ranges, fps,
                  progress_cb=None, cancel_cb=None, source_interlaced=None,
                  media_container=None, drop_reason=None, aspect_stamp=None):
    """Export, passing through only usable audio tracks.

    Broken secondary tracks (0 channels / no sample rate) are detected and
    excluded up front, because passing them through can make smartcut silently
    drop the video.  If the export still fails, we retry with the primary
    track only as a last resort.

    `media_container` lets the caller hand over one it has already built.
    Constructing a MediaContainer walks the entire file to map its GOPs and
    packet timestamps - three and a half minutes for a 21 GB Blu-ray on a
    network share - and the caller has invariably built one already to work out
    the segments.  Building a second was doubling that wait before any cutting
    began.

    Returns the number of audio tracks actually written.
    """
    total_scenes = len(keep_ranges)

    # Detect which audio tracks are actually usable and skip the rest.
    usable = _usable_audio_tracks(source_path, n_audio)
    n_written = len(usable)

    logger.debug(
        "Usable audio tracks: %s (of %d)", usable, n_audio
    )

    mc = media_container if media_container is not None \
        else MediaContainer(source_path)
    seg_info = _build_seg_info(mc, segments, keep_ranges, fps)

    _log_segment_plan(seg_info, total_scenes)

    prog = _Progress(progress_cb, seg_info, total_scenes) if progress_cb else None
    cancel = _Cancel(cancel_cb) if cancel_cb else None

    audio_info = AudioExportInfo(
        output_tracks=_passthru_for_indices(n_audio, usable)
    )

    first_error = None      # a failure the audio retry cannot be about
    try:
        err = _call_smartcut(mc, segments, out_path,
                        audio_export_info=audio_info, log_level="warning",
                        video_settings=_video_settings(source_interlaced,
                                                       aspect_stamp),
                        progress=prog, cancel_object=cancel)
        if err is None:
            # smart_cut deletes its output and returns quietly when stopped,
            # exactly as it returns from a finished cut, so the log said
            # "finished OK" for a Cancel and the next step then failed on the
            # missing file.  Ask (code scan, 2026-11-13).
            if cancel_cb is not None and cancel_cb():
                raise _Cancelled()
            logger.info(
                "smartcut: finished OK (%d audio track%s written)",
                n_written, "" if n_written == 1 else "s",
            )
            if drop_reason is not None:
                drop_reason["kept"] = list(usable)
            return n_written
    except Exception as exc:
        # Warning rather than exception(), which logs at ERROR.  A retry
        # follows immediately and usually succeeds, so this is a recoverable
        # step in a working export, not a failure.
        #
        # The commonest cause is known: a parameterless audio track (an
        # audio-description stream declaring no channels or sample rate)
        # that avformat_write_header rejects with EINVAL.  That gets one
        # plain line - a full traceback for it read as a crash to the user
        # (2026-09-25, a join including an ITV2 recording) when the next
        # line had already dealt with it.  Anything else keeps the full
        # traceback, because an unexplained first failure is exactly what
        # it is for.
        message = str(exc)
        if "returned 22" in message or "Invalid argument" in message:
            logger.warning(
                "smartcut: the file header could not be written with every "
                "audio track (%s) - usually an audio track that declares no "
                "channels or sample rate. Retrying without it.", message)
        else:
            logger.warning("smartcut: first attempt raised", exc_info=True)
            first_error = message

    # Already down to the primary track only - nothing more to drop.
    if n_written <= 1:
        # A failure that is not about the audio header is reported as what
        # it is.  "May need repairing" sent a user with an undamaged
        # recording carrying teletext - which the cutter could not copy -
        # off to Quick Stream Fix, which could not have helped (2026-10-27).
        if first_error:
            raise ExportError(
                f"Export failed: {first_error}. See the log for details.")
        if n_audio == 0:
            # A silent export asked for no tracks at all, so "retry with
            # fewer" has nothing to offer and the usual message would send
            # the user looking at audio that was never involved.
            raise ExportError(
                "Export failed while writing a silent file. The source "
                "video stream may need repairing first."
            )
        raise ExportError(
            "Export failed even with a single audio track. The source stream "
            "may need repairing first."
        )

    # Retry: primary audio only.
    logger.warning(
        "smartcut: first attempt failed; retrying with the primary audio "
        "track only (was %d track(s))", n_written,
    )
    mc = MediaContainer(source_path)
    seg_info = _build_seg_info(mc, segments, keep_ranges, fps)
    prog = _Progress(progress_cb, seg_info, total_scenes) if progress_cb else None
    cancel = _Cancel(cancel_cb) if cancel_cb else None

    tracks = [AudioExportSettings(codec="passthru")]
    tracks += [None] * (n_audio - 1)
    audio_info = AudioExportInfo(output_tracks=tracks)

    err = _call_smartcut(mc, segments, out_path,
                    audio_export_info=audio_info, log_level="warning",
                    video_settings=_video_settings(source_interlaced,
                                                       aspect_stamp),
                    progress=prog, cancel_object=cancel)
    if err is not None:
        raise ExportError(f"Export failed: {err}")

    logger.info("smartcut: finished OK on retry (primary audio only)")

    # Say why the tracks went, so the completion summary does not describe a
    # muxing failure as a silent track that cost nothing.  That message read
    # "carries no audio at all ... Nothing was lost" while a working audio
    # description was being discarded, which is exactly the wording that keeps
    # a real fault from being noticed.
    if drop_reason is not None:
        drop_reason["failed"] = True
        drop_reason["kept"] = [0]

    return 1


# For any ffmpeg step that RE-ENCODES audio: follow the timestamps and fill a
# gap with silence, rather than butt the next samples up against the last.
# An encoder works sample after sample, so a sparse track - UK broadcast
# audio description is often sent only while the narrator speaks - came out
# with every gap removed: a 5USA recording's narration finished 119 s into a
# 249 s MP4 (2026-10-04).  A continuous track has no gaps, so nothing changes.
FILL_AUDIO_GAPS = ["-af", "aresample=async=1"]


# Surgical per-run audio repair.  Substitutes payloads while preserving every
# timestamp; see export/audio_substitute.py and the call site in
# export_ranges().
AUDIO_REPAIR_ENABLED = True


# Cover pictures, by codec: the MIME type Matroska files them under and the
# extension a file of that kind takes.  An .mp4 holds only the first three as
# cover art.
_COVER_KINDS = {
    "mjpeg": ("image/jpeg", ".jpg"),
    "png": ("image/png", ".png"),
    "bmp": ("image/bmp", ".bmp"),
    "webp": ("image/webp", ".webp"),
    "gif": ("image/gif", ".gif"),
}
_MP4_COVER_CODECS = ("mjpeg", "png", "bmp")


def _cover_pictures(path):
    """The source's cover pictures, as [(stream index, codec, file name)].

    FFmpeg reports these as video streams marked attached_pic, whether the
    file is an MP4 with cover art (youtube-dl embeds the thumbnail) or a
    Matroska file with an image attachment.
    """
    try:
        raw = subprocess.run(
            ["ffprobe", "-hide_banner", "-loglevel", "error",
             "-show_entries",
             "stream=index,codec_name:stream_disposition=attached_pic"
             ":stream_tags=filename",
             "-of", "json", path],
            capture_output=True, text=True, errors="replace", timeout=60,
        ).stdout
        streams = json.loads(raw or "{}").get("streams", [])
    except Exception:
        return []
    return [
        (s["index"], s.get("codec_name") or "",
         (s.get("tags") or {}).get("filename") or "")
        for s in streams
        if (s.get("disposition") or {}).get("attached_pic") == 1
    ]


# --- Programme title and description (2.19.0) ---------------------------- #
#
# Read from the recording's broadcast guide (repair/epg.programme_details) and
# written into an .mkv or .mp4 so players show what the programme is.  A .ts
# has nowhere to put them.  On by default; Settings > Files & folders turns
# it off.

_TS_EXTENSIONS = (".ts", ".m2ts", ".mts", ".tp", ".trp")


def _programme_details_for(source_path, keep_ranges, frame_index):
    """{"title", "description"} for the programme being saved, or None.

    Taken at the middle of what is kept, so the padding before the programme
    - usually the end of the one before - is not what names it.  Logs what
    it found or why there is nothing, which is the only report: a missing
    description is not a fault anyone needs to act on.
    """
    try:
        from config.loader import ensure_config
        on = ensure_config().get("settings", {}).get(
            "write_programme_details", True)
    except Exception:
        on = True
    if not on:
        logger.info("Programme details: not written (turned off in Settings).")
        return None
    if not str(source_path).lower().endswith(_TS_EXTENSIONS):
        return None
    try:
        total = int(getattr(frame_index, "frame_count", 0) or 0)
        kept = [(int(a), int(b)) for a, b in keep_ranges]
        length = sum(b - a + 1 for a, b in kept)
        frame = kept[0][0] if kept else 0
        half = length // 2
        for a, b in kept:
            if half <= b - a:
                frame = a + half
                break
            half -= b - a + 1
        fraction = frame / total if total else 0.5
    except Exception:
        fraction = 0.5
    from repair.epg import programme_details
    title, description, why = programme_details(source_path, fraction)
    if why:
        logger.info("Programme details: none written - %s.", why)
        return None
    logger.info("Programme details: \"%s\"%s.", title,
                " with a description of %d characters" % len(description)
                if description else ", no description")
    return {"title": title, "description": description or ""}


def _mp4_detail_args(details):
    """ffmpeg output options that put the details on an .mp4."""
    if not details:
        return []
    args = ["-metadata", "title=" + details["title"]]
    if details.get("description"):
        args += ["-metadata", "description=" + details["description"],
                 "-metadata", "comment=" + details["description"]]
    return args


def _write_mkv_details(mkv_path, details, cancel_cb=None):
    """Put the details on a finished .mkv in place, with mkvpropedit.

    The segment title is what players show; the description goes in a
    global DESCRIPTION tag, Matroska's own name for it.  Nothing is remuxed.
    The title is NOT repeated as a global TITLE tag: players read both, and
    mpv showed "The Dukes of Hazzard / The Dukes of Hazzard" (2026-12-16).
    Returns None on success, or why not, in English for the log.
    """
    exe = _mkvpropedit_exe()
    if not exe:
        return "mkvpropedit (part of MKVToolNix) was not found"
    from xml.sax.saxutils import escape
    tags = mkv_path + ".tags.tmp.xml"
    args = [exe, mkv_path, "--edit", "info", "--set",
            "title=" + details["title"]]
    try:
        if details.get("description"):
            with open(tags, "w", encoding="utf-8") as f:
                f.write(
                    '<?xml version="1.0" encoding="UTF-8"?>\n<Tags><Tag>'
                    "<Targets><TargetTypeValue>50</TargetTypeValue></Targets>"
                    "<Simple><Name>DESCRIPTION</Name><String>%s</String>"
                    "</Simple></Tag></Tags>\n"
                    % escape(details["description"]))
            args += ["--tags", "global:" + tags]
        proc = _run_cancellable(args, cancel_cb=cancel_cb)
        # mkvpropedit exits 1 for warnings, with the change made.
        if proc.returncode not in (0, 1):
            if cancel_cb is not None and cancel_cb():
                raise _Cancelled()
            return "mkvpropedit failed (rc=%s): %s" % (
                proc.returncode,
                ((proc.stdout or "") + (proc.stderr or "")).strip()[:300])
    finally:
        _safe_remove(tags)
    return None


def _carry_cover_picture(source_path, out_path, out_kind, cancel_cb=None):
    """Put the source's cover picture into the finished file.

    The cut copies the programme's own streams and nothing else, so a cover
    picture used to vanish from every export without a word.  It is added to
    the finished file afterwards: an .mp4 is remuxed with it as cover art,
    and an .mkv has it attached in place by mkvpropedit.  A transport stream
    has nowhere to put one.

    Returns None when there was nothing to do or the picture was kept, and
    otherwise the reason it was not, in English for the log and the summary.
    """
    covers = _cover_pictures(source_path)
    if not covers:
        return None
    # A file has one cover in practice; more than one would be a set of
    # attachments that the Matroska branch below carries as they are.
    if out_kind == "ts":
        return "a transport stream (.ts) cannot hold a cover picture"

    if out_kind == "mp4":
        # Put in by _transcode_to_mp4 during the conversion, and carried
        # through a crop or HEVC re-encode by export/crop.py; this only
        # checks it arrived.
        codec = covers[0][1]
        if codec not in _MP4_COVER_CODECS:
            return "an .mp4 cannot hold a %s cover picture" % (codec or "?")
        if not _cover_pictures(out_path):
            return "it could not be added to the .mp4 - see the log"
        logger.info("Cover picture kept (%s).", codec)
        return None

    # Matroska: mkvpropedit adds attachments to the finished file in place,
    # without remuxing anything else.
    exe = _mkvpropedit_exe()
    if not exe:
        return "mkvpropedit (part of MKVToolNix) was not found"
    added = 0
    for index, codec, name in covers:
        mime, ext = _COVER_KINDS.get(codec, ("", ""))
        if not mime:
            logger.warning("Cover picture in stream %d is %s, which "
                           "Snipwright does not know how to attach.",
                           index, codec or "of an unknown kind")
            continue
        name = os.path.basename(name) or ("cover" + ext)
        pic = out_path + ".cover.tmp" + ext
        proc = _run_cancellable(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", source_path, "-map", "0:%d" % index, "-c", "copy",
             "-frames:v", "1", "-f", "image2", "-update", "1", pic],
            cancel_cb=cancel_cb,
        )
        try:
            if (proc.returncode != 0 or not os.path.exists(pic)
                    or os.path.getsize(pic) == 0):
                if cancel_cb is not None and cancel_cb():
                    raise _Cancelled()
                logger.warning("Reading the cover picture failed (ffmpeg "
                               "rc=%s): %s", proc.returncode,
                               (proc.stderr or "").strip()[:500])
                continue
            proc = _run_cancellable(
                [exe, out_path,
                 "--attachment-name", name,
                 "--attachment-mime-type", mime,
                 "--add-attachment", pic],
                cancel_cb=cancel_cb,
            )
            # mkvpropedit exits 1 for warnings, with the change made.
            if proc.returncode not in (0, 1):
                if cancel_cb is not None and cancel_cb():
                    raise _Cancelled()
                logger.warning("Attaching the cover picture failed "
                               "(mkvpropedit rc=%s): %s", proc.returncode,
                               ((proc.stdout or "") + (proc.stderr or ""))
                               .strip()[:500])
                continue
            added += 1
        finally:
            _safe_remove(pic)
    if not added:
        return "it could not be attached to the .mkv - see the log"
    logger.info("Cover picture%s kept as %s.",
                "s" if added > 1 else "",
                "attachments" if added > 1 else "an attachment")
    return None


def _tiny_cut_duration_args(ts_path):
    """ffmpeg options that keep the last frame of a cut of one to a few frames.

    A transport stream carries no packet durations; ffmpeg works them out
    from the frame rate it measures, and from one to three frames it cannot
    measure one.  The last frame then had no duration, the MP4's edit list
    ended where it began, and players showed one frame fewer - an export of
    a single frame came out with none (2026-12-13, on a real Channel 4 HD
    recording as well as the test files).  Give any packet without a
    duration one frame's worth.  Only for such a tiny cut, so every
    ordinary export is written exactly as before.
    """
    if _count_output_frames(ts_path) >= 8:
        return []
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate,time_base",
             "-of", "default=noprint_wrappers=1", "-f", "mpegts", ts_path],
            capture_output=True, text=True, errors="replace").stdout
        vals = dict(l.split("=", 1) for l in out.split() if "=" in l)
        fps = Fraction(vals["r_frame_rate"])
        tb = Fraction(vals["time_base"])
        ticks = int(round(1 / (fps * tb)))
    except Exception:
        return []
    if ticks <= 0:
        return []
    return ["-bsf:v:0",
            "setts=pts=PTS:dts=DTS:duration=if(DURATION\\,DURATION\\,%d)" % ticks]


def _transcode_to_mp4(
        ts_path, mp4_path, video_codec, interlaced,
        total_seconds=0.0, progress_cb=None,
        cancel_cb=None, ad_source=None, drop_audio=False, cover=None,
        segment_durations=None, extra_marks=None, audio_sources=None,
        details=None,
):
    """Convert the freshly-cut .ts into an .mp4.

    Broadcast audio (LATM-muxed AAC, or MP2 on SD) and SD MPEG-2 video can't
    be stream-copied into MP4, which is why a straight copy fails.  So:
      - audio is re-encoded to AAC when MP4 cannot carry it as it stands,
        and copied untouched when it can - which, since the configuration
        repair runs before this, is now the usual case for broadcast AAC,
      - video is stream-copied when it's already MP4-friendly (H.264/HEVC),
        so HD stays lossless and fast; otherwise it's re-encoded to H.264,
      - an interlaced source that has to be re-encoded is deinterlaced.

    ffmpeg reports progress on stdout (-progress) so the bar can move and show
    an ETA during the encode.  We write to a temporary name in the same folder
    and only rename it into place when finished, so an external tool watching
    for the final filename can't grab or rename a half-written file.
    """
    # VP9 and AV1 go into MP4 as they are too - a YouTube download's VP9
    # was being re-encoded to H.264 for no reason (2026-10-17).
    copy_video = (video_codec or "").lower() in ("h264", "hevc", "vp9", "av1")

    # Write under a non-media temp name, then atomically rename on success.
    part_path = mp4_path + ".vrd-encoding.tmp"

    # An audio track with no packets in the cut - a broadcast audio-description
    # PID that was silent through the kept scenes - has no sample rate and no
    # timebase.  Mapped into an MP4 encode it stalls the muxer outright:
    # ffmpeg holds video packets back waiting for audio that never arrives
    # ("Too many packets buffered for output stream 0:0"), the filter graph
    # fails with a 1/0 timebase, and the result is a zero-byte file.  Leave
    # such tracks out; they carry nothing to lose.
    dead_audio = _unwritable_audio_streams(ts_path)
    if dead_audio:
        logger.info(
            "MP4: leaving out %d empty audio track(s) - they carry no audio in "
            "the kept scenes and would stall the encode.", len(dead_audio)
        )

    # The chapters, as ffmpeg metadata beside the output; removed below.
    meta_path = None
    if segment_durations:
        meta_path = _write_ffmetadata_chapters(
            mp4_path + ".chapters.tmp.txt", segment_durations, extra_marks)

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-y",
        *DEEP_PROBE,
        # Keep the cut's timestamps: without this ffmpeg flattens a sparse
        # audio-description track on the way IN, and nothing later - not
        # even filling gaps with silence - can put the narration back where
        # it belongs (5USA, 2026-10-04; see FILL_AUDIO_GAPS).
        "-copyts",
        "-i", ts_path,
        # Before any output option: ffmpeg applies what precedes an -i to
        # that input.
        *(["-i", cover[0]] if cover else []),
        *(["-i", meta_path] if meta_path else []),
        "-map", "0:v:0",
        "-map", "0:a?",
    ]
    for a in dead_audio:
        cmd += ["-map", "-0:a:%d" % a]

    # The video options below name the programme's stream (v:0) rather than
    # every video stream, so that a cover picture taken in here is copied as
    # it is instead of deinterlaced and encoded as a one-frame H.264 video.
    # With the one video stream there was before, the two mean the same.
    if copy_video:
        cmd += ["-c:v", "copy"]
    else:
        cmd += [
            "-c:v:0", "libx264",
            "-preset", "medium",
            "-crf", "20",
            # Keep the source's bit depth rather than flattening 10-bit to 8.
            "-pix_fmt:v:0", pixfmt_for_output(ts_path, "libx264"),
        ]
        if interlaced:
            cmd += ["-filter:v:0", "yadif"]
    if cover:
        # The source's cover picture goes in during this pass rather than in
        # a remux afterwards.  A second remux of the finished .mp4 was tried
        # and lost the last Opus frame - 20ms - to the edit list.
        # Chapters and tags from the cut only.  Left to itself ffmpeg takes
        # chapters from the first input that has any, which put the uncut
        # source's chapter list on the cut.
        cmd += ["-map", "1:%d" % cover[1],
                "-c:v:1", "copy", "-disposition:v:1", "attached_pic",
                "-map_metadata", "0"]
    # Chapters from the metadata file only.  An .mp4 used to get none at
    # all: only the .mkv was ever given the scene joins and the user's marks.
    # Stated even without one, because ffmpeg otherwise takes chapters from
    # the first input that has any - the cover input is the source itself,
    # and that put the uncut recording's chapter list on the cut.
    if meta_path:
        cmd += ["-map_chapters", "2" if cover else "1"]
    elif cover:
        cmd += ["-map_chapters", "-1"]

    # Copy the audio when MP4 can carry it as it is.  Re-encoding was there for
    # broadcast LATM AAC and MP2, which MP4 cannot hold - but it was applied to
    # everything, so an MP4 source with E-AC-3 or AAC had perfectly good audio
    # decoded and re-encoded for no reason: slower, and larger, since 192 kbps
    # AAC can exceed what a well-encoded source was already using.
    MP4_NATIVE_AUDIO = ("aac", "eac3", "ac3", "mp3", "alac", "opus", "flac")
    src_audio = {name for _idx, name in _audio_codec_names(ts_path)}
    # Set by the copy branch below.  Which branch runs is not knowable before
    # this point, which is why the phase is announced from here rather than by
    # the caller - see the note where it is reported.
    copy_audio = False
    if drop_audio:
        # A silent export: the cut file already has no audio, so -an is
        # belt and braces.  It also skips the metadata work below, which
        # probes the source for dispositions and languages that no longer
        # have a track to belong to.
        logger.info("MP4: writing a silent file (no audio).")
        copy_audio = True
        cmd += ["-an"]
    elif src_audio and src_audio.issubset(set(MP4_NATIVE_AUDIO)) \
            and not ("aac" in src_audio and _ts_audio_config_varies(ts_path)):
        logger.info("MP4: copying the audio as-is (%s).",
                    ", ".join(sorted(src_audio)))
        cmd += ["-c:a", "copy"]
        copy_audio = True
    elif "aac" in src_audio:
        # Broadcast AAC whose channel configuration varies within the cut.
        # Copying it into MP4 gives a track with the right packet count and no
        # sound: one esds header cannot describe both halves.  Re-encoding
        # collapses it to one configuration, which is the only thing MP4 can
        # hold.  This is the same wall Matroska hits, and had no equivalent
        # check here - MP4 copied regardless and never looked at the result.
        logger.info(
            "MP4: re-encoding the audio to AAC - the recording changes its "
            "channel configuration within the cut, which MP4 cannot carry as "
            "a copy."
        )
        # Same reasoning as the MKV rebuild: keep the majority configuration
        # rather than downmix a surround programme for the sake of a stereo
        # bumper.
        channels, bitrate = _dominant_audio_profile(ts_path)
        cmd += ["-c:a", "aac", "-ac", str(channels), *FILL_AUDIO_GAPS]
        if bitrate:
            cmd += ["-b:a", "%dk" % (bitrate // 1000)]
    else:
        if src_audio:
            logger.info(
                "MP4: re-encoding the audio to AAC - MP4 can't carry %s.",
                ", ".join(sorted(src_audio - set(MP4_NATIVE_AUDIO))),
            )
        # No -ac here: the codec is the problem, not the layout, so the
        # source's own channels come across untouched.  The bitrate follows
        # the source too rather than the flat 192k this used to impose.
        _channels, bitrate = _dominant_audio_profile(ts_path)
        cmd += ["-c:a", "aac", *FILL_AUDIO_GAPS]
        if bitrate:
            cmd += ["-b:a", "%dk" % (bitrate // 1000)]
    # Reproduce the source's audio dispositions and language.  MP4 is the one
    # container whose players don't surface the visual-impaired disposition as
    # a label, so for an audio-description track we ALSO set the handler name
    # (the only thing MP4 players show as a track label) to "visual impaired".
    # Other tracks get no name - matching the source, which names nothing.
    if not drop_audio:
        cmd += _ffmpeg_audio_meta_args(ad_source or ts_path, skip=dead_audio,
                                       sources=audio_sources)
        out_pos = 0
        for i, info in enumerate(_source_audio_meta(ad_source or ts_path,
                                                    sources=audio_sources)):
            if i in dead_audio:
                continue
            if "visual_impaired" in info["dispositions"]:
                cmd += ["-metadata:s:a:%d" % out_pos,
                        "handler_name=visual impaired"]
            out_pos += 1
    # The programme's title and description from the broadcast guide, as the
    # file's own tags - written here, during the one conversion, because a
    # second remux of a finished .mp4 lost the last Opus frame (see cover).
    cmd += _mp4_detail_args(details)
    cmd += _tiny_cut_duration_args(ts_path) if copy_video else []
    # Stated, or a newer ffmpeg picks a clock that leaves the file silent in
    # Firefox - see export/mp4_clock.py.
    cmd += mp4_clock_args()
    cmd += [
        "-movflags", "+faststart",
        "-f", "mp4",
        "-progress", "pipe:1",
        part_path,
    ]

    # Announce the phase HERE, now that both decisions are known, and not in
    # the caller.
    #
    # The caller used to pick the label from the video codec alone and report
    # it before this function was even entered, so a run that copied both
    # streams still said "Recoding...".  On a repaired broadcast recording that
    # is exactly what happens: the configuration repair leaves the audio
    # copyable, the video is already H.264, and nothing is re-encoded at all -
    # yet the user was told their 5.1 film was being recoded, with no way to
    # tell that from the case where it really was being downmixed to stereo.
    # Confirmed against a real export: the log said "copying the audio as-is"
    # and the output had six channels, while the dialog said "Recoding".
    if not copy_video:
        phase = "recode_full"
    elif not copy_audio:
        phase = "recode_audio"
    else:
        phase = "repackage_mp4"
    if progress_cb is not None:
        progress_cb({
            "percent": 1,
            "phase": phase,
            "scene": 1,
            "total_scenes": 1,
        })

    try:
        _run_mp4_conversion(cmd, part_path, mp4_path, total_seconds,
                            progress_cb, cancel_cb, phase)
    finally:
        _safe_remove(meta_path)


def _run_mp4_conversion(cmd, part_path, mp4_path, total_seconds,
                        progress_cb, cancel_cb, phase):
    """Run _transcode_to_mp4's ffmpeg command, reporting progress."""
    # stderr to a temp file, never a pipe - see utils/proc.py.
    proc, err_file = popen_progress(cmd)

    try:
        for line in proc.stdout:
            if cancel_cb is not None and cancel_cb():
                proc.kill()
                proc.wait()
                if os.path.exists(part_path):
                    try:
                        os.remove(part_path)
                    except OSError:
                        pass
                raise _Cancelled()
            line = line.strip()
            if (
                line.startswith("out_time=")
                and total_seconds > 0
                and progress_cb is not None
            ):
                stamp = line.split("=", 1)[1].strip()
                try:
                    h, m, s = stamp.split(":")
                    done = int(h) * 3600 + int(m) * 60 + float(s)
                except ValueError:
                    continue
                pct = max(1, min(99, int(done / total_seconds * 100)))
                progress_cb({
                    "percent": pct,
                    "phase": phase,
                    "scene": 1,
                    "total_scenes": 1,
                })
        err = read_stderr(err_file)
    finally:
        proc.wait()

    if proc.returncode != 0:
        if os.path.exists(part_path):
            try:
                os.remove(part_path)
            except OSError:
                pass
        raise ExportError(
            "MP4 conversion failed:\n" + (err or "").strip()
        )

    os.replace(part_path, mp4_path)


def _audio_stream_seconds(path, track):
    """Length in seconds of audio track `track` alone, or 0.0 if not given."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a:%d" % track,
             "-show_entries", "stream=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True, errors="replace",
        ).stdout.split()
        return float(out[0]) if out else 0.0
    except (ValueError, IndexError, OSError):
        return 0.0


def _progress_seconds(prog_path):
    """Largest out_time an ffmpeg -progress run recorded, in seconds."""
    try:
        with open(prog_path, "r") as f:
            text = f.read()
    except OSError:
        return 0.0
    best = 0
    for line in text.splitlines():
        if line.startswith("out_time_us="):
            v = line.split("=", 1)[1].strip()
            if v.lstrip("-").isdigit():
                best = max(best, int(v))
    return best / 1_000_000.0


def _one_audio_track_decodes(path, track=0):
    """True if audio track ``track`` decodes to a usable length.

    The aac_latm a mid-stream copy produces is normally perfectly decodable, so
    the broadcast audio can be kept as-is (copied for .ts/.mkv, re-encoded only
    for .mp4).  But a broadcast can change audio configuration partway through
    (stereo<->surround at break points), and ffmpeg re-initialises its decoder
    across such a change - a recoverable event we must NOT treat as fatal.  So
    we decode the whole track and judge by how much actually came out, instead
    of aborting on the first warning (which used to push these legitimately-
    copyable files into a needless rebuild).  Only a track that yields almost
    nothing fails.  It's an audio-only decode to null, far cheaper than the
    rebuild it guards."""
    # Judged against the track's OWN length where the container gives one,
    # not the whole file's: an audio-description track is sparse, and one
    # whose narration ends early in the cut decoded "too little" against the
    # file and was taken for broken - sending a lossless graft to the lossy
    # re-encode of every track (code scan, 2026-11-13).
    expected = _audio_stream_seconds(path, track) or _container_seconds(path)
    prog = path + (".decodecheck%d" % track)
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-progress", prog, "-i", path,
             "-map", "0:a:%d" % track, "-vn", "-f", "null", "-"],
            capture_output=True, text=True, errors="replace",
        )
        decoded = _progress_seconds(prog)
    except Exception:
        logger.exception("Audio decode check raised")
        return False
    finally:
        try:
            os.remove(prog)
        except OSError:
            pass

    # A usable track decodes essentially the whole way; a broken one yields next
    # to nothing.  Require at least half the running time, with a small absolute
    # floor so very short jobs aren't tripped up.
    floor = max(2.0, 0.5 * expected) if expected > 0 else 2.0
    ok = result.returncode == 0 and decoded >= floor
    if not ok:
        tail = (result.stderr or "").strip().splitlines()
        logger.warning(
            "Audio track %d not usable as-is (rc=%s, decoded %.1fs of ~%.1fs); "
            "rebuilding from source. ffmpeg: %s",
            track, result.returncode, decoded, expected,
            tail[-1] if tail else "(no error output)",
        )
    return ok


def _audio_decodes(path):
    """True if the file's first audio track decodes to a usable length."""
    return _one_audio_track_decodes(path, 0)


def _all_audio_tracks_decode(path):
    """True only if *every* audio track in the file decodes to a usable length.

    Used to verify a multi-track lossless graft: a mis-synced or mangled
    secondary track (e.g. audio description) must not be shipped, so if any
    track fails to decode the caller falls back to the re-encode rebuild.  A
    file with no audio tracks is considered fine (there's nothing to break).
    """
    n = len(_audio_codecs(path))
    if n <= 1:
        return _audio_decodes(path)
    for t in range(n):
        if not _one_audio_track_decodes(path, t):
            return False
    return True


def _cut_audio_intact(path):
    """True if the cut's first audio track is still structurally sound AAC.

    Inside the aac_latm branch the source is known to be AAC, so if the cut's
    audio is no longer in the AAC family we know smartcut's straight copy
    mangled it - ffprobe reports the mistyped result as mp3, and neither
    mkvmerge nor players can read it.  When that happens the copy must not be
    trusted (a lenient decode check can still pass on it); the audio has to be
    rebuilt from source instead.
    """
    codecs = _audio_codecs(path)
    if not codecs:
        return False
    return (codecs[0] or "").lower() in ("aac", "aac_latm")


# Video a transport stream carries - see the intermediate choice in
# _export_ranges().
TS_VIDEO_CODECS = ("h264", "hevc", "mpeg2video", "mpeg1video")

# The summary's "<headline> - see logs".  A template rather than a pasted-on
# suffix, so the dialog can translate both halves.
_SEE_LOGS = QT_TRANSLATE_NOOP("ExportNotes", "%s - see logs")

# Headlines for the summary's notes and errors, marked here for translation
# (see utils/note_text.py).  The log keeps the English; the dialog shows them
# in the user's language.  Counted ones come as (one, many) pairs.
_NOTE_AUDIO_UNWRITTEN = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d audio track could not be written"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d audio tracks could not be written"),
)
_NOTE_AUDIO_SILENT = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d silent audio track not carried over"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d silent audio tracks not carried over"),
)
_NOTE_AD_DROPPED = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d audio-description track not carried over"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d audio-description tracks not carried over"),
)
_NOTE_AUDIO_EMPTY = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d empty audio track skipped"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d empty audio tracks skipped"),
)
_NOTE_AUDIO_MISSING = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d audio track missing"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d audio tracks missing"),
)
_NOTE_MP4_NO_AUDIO = QT_TRANSLATE_NOOP("ExportNotes", "audio missing from the MP4")
_NOTE_ADJUST_FAILED = QT_TRANSLATE_NOOP("ExportNotes", "audio adjustment not applied")
_NOTE_NO_AUDIO = QT_TRANSLATE_NOOP("ExportNotes", "output has no audio")
_NOTE_REPACKAGED = QT_TRANSLATE_NOOP("ExportNotes", "repackaged audio")
_NOTE_COVER_LOST = QT_TRANSLATE_NOOP("ExportNotes", "cover picture not carried over")
_NOTE_SHORTER = QT_TRANSLATE_NOOP("ExportNotes", "output ~%.1fs shorter than the edit")
_NOTE_LONGER = QT_TRANSLATE_NOOP("ExportNotes", "output ~%.1fs longer than the edit")
_NOTE_LEAD_IN = QT_TRANSLATE_NOOP(
    "ExportNotes", "first %.1fs left out - before the recording's first keyframe")
_NOTE_FRAMES_LOST = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d frame is missing near a cut"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d frames are missing near the cuts"),
)
_NOTE_ASPECT_FAILED = QT_TRANSLATE_NOOP(
    "ExportNotes", "the display aspect could not be set")
_NOTE_RECODE_FAILED = QT_TRANSLATE_NOOP(
    "ExportNotes",
    "video could not be re-encoded - the file is in the original codec, "
    "not the one the profile asked for")


def _level_filter(mode, value, sample_rate=0):
    """The ffmpeg filter for a loudness mode, or None for no processing.

    Kept as one small function so the mapping from a profile setting to an
    ffmpeg filter is in one readable place rather than spread through the
    command builder.
    """
    if mode == "normalise":
        # EBU R128.  The measurements are filled in by the caller after a
        # measuring pass - see _measure_loudness.  Without them loudnorm has to
        # estimate as it goes and misses the target by a couple of LUFS, which
        # rather defeats the point of asking for a specific loudness.
        #
        # loudnorm works internally at 192 kHz and leaves its output there, so
        # it has to be resampled back afterwards.  Without this, 8 kHz CCTV
        # audio came out at 96 kHz - twelve times the data for no gain
        # whatsoever, since upsampling cannot add detail that was never there.
        f = "loudnorm=I=%.1f:TP=-1.5:LRA=11" % float(value)
        if sample_rate:
            f += ",aresample=%d" % int(sample_rate)
        return f
    if mode == "dynamic":
        # Compresses the range, which is what makes quiet dialogue audible
        # without the loud moments becoming painful.
        return "dynaudnorm=f=200:g=15"
    if mode == "gain":
        return "volume=%.1fdB" % float(value)
    return None


def _container_for(path):
    """(ffmpeg format name, file extension) for an existing file.

    Asks ffprobe rather than trusting the extension, then narrows the answer to
    something ffmpeg will accept as an output format - the probe reports
    "matroska,webm" for an .mkv, which is a list of possibilities rather than a
    muxer name.
    """
    fmt = ""
    try:
        fmt = run_quick(
            ["ffprobe", "-v", "error", "-show_entries", "format=format_name",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, errors="replace",
        ).stdout.strip()
    except OSError:
        pass

    first = (fmt.split(",")[0] or "").strip()
    ext = os.path.splitext(path)[1] or ".ts"
    known = {
        "mpegts": "mpegts", "matroska": "matroska", "webm": "matroska",
        "mov": "mp4", "mp4": "mp4", "m4a": "mp4",
        "avi": "avi", "mpeg": "mpeg", "asf": "asf", "flv": "flv",
    }
    if first in known:
        return known[first], ext
    # Unrecognised: fall back on the extension, and finally on MPEG-TS, which
    # is what every intermediate in this exporter uses.
    by_ext = {".mkv": "matroska", ".mp4": "mp4", ".m2ts": "mpegts",
              ".ts": "mpegts", ".avi": "avi", ".mov": "mp4",
              ".mpg": "mpeg", ".mpeg": "mpeg"}
    return by_ext.get(ext.lower(), "mpegts"), ext


def _measure_loudness(path, stream_index, target):
    """Measure a track's loudness, returning loudnorm parameters for pass two.

    loudnorm in one pass has to estimate the programme's loudness while it is
    still reading it, and lands a couple of LUFS off.  Measuring first and
    handing the figures back gets it exact.  Returns a filter string, or None
    if the measurement failed - in which case the caller falls back to the
    single-pass form rather than giving up on normalising at all.
    """
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", path,
        "-map", "0:a:%d" % stream_index,
        "-af", "loudnorm=I=%.1f:TP=-1.5:LRA=11:print_format=json" % target,
        "-f", "null", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("Loudness measurement failed: %s", exc)
        return None

    text = proc.stderr or ""
    match = re.search(r"\{[^{}]*input_i[^{}]*\}", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
        return (
            "loudnorm=I=%.1f:TP=-1.5:LRA=11"
            ":measured_I=%s:measured_TP=%s:measured_LRA=%s"
            ":measured_thresh=%s:offset=%s:linear=true"
            % (target, data["input_i"], data["input_tp"], data["input_lra"],
               data["input_thresh"], data["target_offset"])
        )
    except (ValueError, KeyError) as exc:
        logger.debug("Couldn't read loudness measurements: %s", exc)
        return None


def _apply_audio_adjustments(path, sync_ms=0, downmix="keep",
                             audio_bitrate=0, level_mode="none",
                             level_value=0.0, progress_cb=None,
                             cancel_cb=None):
    """Delay the audio and/or fold surround down to stereo, in place.

    Runs on the cut intermediate, before any container conversion, so both
    adjustments apply whatever the eventual output format.

    The two are quite different in cost.  A delay is only a timestamp shift, so
    the audio is still stream-copied and nothing is re-encoded.  A downmix has
    to decode and re-encode the affected tracks - there is no way to fold six
    channels into two without doing so - and only tracks that actually have
    more than two channels are touched; a stereo track is copied untouched
    rather than needlessly re-encoded.

    Returns True if the file was changed, False if there was nothing to do or
    the attempt failed (in which case the file is left exactly as it was - an
    adjustment that cannot be made is not worth losing a good cut over).
    """
    want_sync = bool(sync_ms)
    want_downmix = downmix == "stereo"
    level = _level_filter(level_mode, level_value)
    if not (want_sync or want_downmix or level):
        return False

    try:
        tracks = _audio_track_info(path)
    except Exception:
        tracks = []
    if not tracks:
        return False

    # Only fold tracks that are actually surround.  _audio_track_info returns
    # (channels, profile) tuples, not dicts.
    surround = [i for i, t in enumerate(tracks) if (t[0] or 0) > 2]
    if want_downmix and not surround:
        want_downmix = False
        logger.info("Downmix requested but no track has more than two "
                    "channels - leaving the audio alone.")
    if not (want_sync or want_downmix or level):
        return False

    if progress_cb is not None:
        progress_cb({"percent": -1, "phase": "graft_audio"})

    # Normalisation is measured first so it can hit the target exactly.  The
    # measurement is of the primary track: applying one programme-wide offset
    # keeps the tracks in step with each other, which matters when one of them
    # is a commentary or description meant to sit alongside the main mix.
    if level_mode == "normalise":
        # Keep the source's sample rate: loudnorm would otherwise leave its
        # 192 kHz working rate in the output.
        rate = 0
        try:
            rate = int(run_quick(
                ["ffprobe", "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=sample_rate",
                 "-of", "default=nw=1:nk=1", path],
                capture_output=True, text=True, errors="replace",
            ).stdout.strip().splitlines()[0])
        except (ValueError, IndexError, OSError):
            rate = 0
        level = _level_filter(level_mode, level_value, rate)
        measured = _measure_loudness(path, 0, float(level_value))
        if measured:
            level = measured + (",aresample=%d" % rate if rate else "")
        else:
            logger.info("Couldn't measure loudness; normalising in one pass, "
                        "which lands within a couple of LUFS of the target.")

    # Write back in the container the file is already in.  Forcing MPEG-TS was
    # fine while this only ever ran on the .ts intermediate that .mkv and .mp4
    # exports go through, but a "match source" export writes straight to the
    # final file - so an AVI would have had MPEG-TS written into it under an
    # .avi name, and PCM audio in MPEG-TS fails outright ("first pts and dts
    # value must be set").
    fmt, ext = _container_for(path)
    tmp = path + ".sync" + ext
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if want_sync:
        # -itsoffset before the SECOND input shifts only that input's
        # timestamps.  The file is opened twice: once for video, once for the
        # audio being moved.  Positive delays the sound, negative advances it.
        cmd += ["-i", path, "-itsoffset", "%.3f" % (sync_ms / 1000.0),
                "-i", path,
                "-map", "0:v", "-map", "1:a", "-map", "0:s?"]
    else:
        cmd += ["-i", path, "-map", "0"]
    cmd += ["-map", "-0:d", "-ignore_unknown"]

    cmd += ["-c:v", "copy", "-c:s", "copy", *subtitle_flags(path, tmp)]
    if want_downmix or level:
        # A level filter has to touch every track - you cannot change the
        # loudness of packets you are copying.  A downmix on its own only
        # touches the surround tracks and copies the rest untouched.
        for pos in range(len(tracks)):
            fold = pos in surround and want_downmix
            if fold or level:
                cmd += ["-c:a:%d" % pos, "aac"]
                if fold:
                    cmd += ["-ac:a:%d" % pos, "2"]
                if level:
                    cmd += ["-filter:a:%d" % pos, level]
                if audio_bitrate:
                    cmd += ["-b:a:%d" % pos, "%dk" % audio_bitrate]
            else:
                cmd += ["-c:a:%d" % pos, "copy"]
    else:
        cmd += ["-c:a", "copy"]
    if fmt == "mpegts":
        # Zero-based timestamps, as the cut stages produce.
        cmd += ["-muxpreload", "0", "-muxdelay", "0"]
    cmd += ["-f", fmt, tmp]

    what = []
    if want_sync:
        what.append("audio delay %+d ms" % sync_ms)
    if want_downmix:
        what.append("downmix %d surround track(s) to stereo" % len(surround))
    if level:
        what.append({"normalise": "loudness normalisation to %.1f LUFS"
                                  % float(level_value),
                     "dynamic": "dynamic range compression",
                     "gain": "level change of %+.1f dB" % float(level_value),
                     }.get(level_mode, level_mode))
    logger.info("Applying %s.", " and ".join(what))

    try:
        proc, err_file = popen_progress(cmd)
        proc.wait()
        err = read_stderr(err_file)
    except OSError as exc:
        logger.warning("Audio adjustment could not run (%s); "
                       "keeping the file as cut.", exc)
        _safe_remove(tmp)
        return False

    if proc.returncode != 0 or not os.path.exists(tmp) \
            or os.path.getsize(tmp) == 0:
        logger.warning(
            "Audio adjustment failed (rc=%s); keeping the file as cut. "
            "ffmpeg: %s", proc.returncode, (err or "").strip()[:300]
        )
        _safe_remove(tmp)
        return False

    try:
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("Couldn't put the adjusted audio in place (%s).", exc)
        _safe_remove(tmp)
        return False
    return True


def export_ranges(*args, **kwargs):
    """Export the kept ranges - see _export_ranges(), which does the work.

    Closes every source container the export opened, however it ends.  They
    used to be left to Python's collector, and reference cycles inside them
    meant the source stayed open after the export - and after Close Video -
    until the collector happened to run, which in an idle editor could be
    never.  On a FUSE share a file deleted while open becomes a .fuse_hidden
    file that would not go until Snipwright exited (reported 2026-10-17).
    Only containers made by this thread during this call are closed, so a
    batch export running alongside in another thread is untouched.
    """
    from smartcut.media_container import live_containers
    before = {id(c) for c in live_containers()}

    # With the Working folder set to Use folder, the whole save happens
    # there and only the finished file is brought to the output folder.
    # Every working file the export makes is named from out_path - the .ts
    # or .mkv intermediate, the re-encode, the audio rewrites, the chapter
    # list - so pointing out_path into a folder of the save's own moves the
    # lot, and nothing below needs to know.
    args = list(args)
    if len(args) >= 2:
        final_path = args[1]
    else:
        final_path = kwargs.get("out_path")
    work_dir = _save_work_dir(final_path, args[0] if args
                              else kwargs.get("source_path"))
    work_path = None
    keep_work = False
    if work_dir:
        work_path = os.path.join(work_dir, os.path.basename(final_path))
        if len(args) >= 2:
            args[1] = work_path
        else:
            kwargs["out_path"] = work_path
        kwargs["final_path"] = final_path
    try:
        stats = _export_ranges(*args, **kwargs)
        if work_dir:
            try:
                _deliver(work_path, final_path,
                         progress_cb=kwargs.get("progress_cb"),
                         cancel_cb=kwargs.get("cancel_cb"))
            except ExportError:
                keep_work = True
                raise
            if isinstance(stats, dict):
                stats["out_path"] = final_path
        return stats
    finally:
        for c in live_containers():
            if id(c) not in before:
                try:
                    c.close()
                except Exception:
                    logger.debug("Closing a source container failed",
                                 exc_info=True)
        if work_dir and not keep_work:
            shutil.rmtree(work_dir, ignore_errors=True)


def _save_work_dir(final_path, source_path):
    """A fresh folder in the Working folder for one save, or None to work
    beside the output as always.

    None also when the output is already inside the Working folder - the
    Joiner's scene pieces are, and moving them would gain nothing - when
    the output folder does not exist (the export reports that itself, as it
    always has), and when the output is the recording itself (which the
    export refuses with its own message).
    """
    if not final_path:
        return None
    try:
        from utils.qsf_temp import save_work_root, SAVE_PREFIX
        root = save_work_root()
    except Exception:
        logger.debug("Working folder lookup failed", exc_info=True)
        return None
    if not root:
        return None
    out_dir = os.path.dirname(os.path.abspath(final_path))
    if not os.path.isdir(out_dir):
        return None
    try:
        from utils.same_file import is_same_file
        if source_path and is_same_file(final_path, source_path):
            return None
    except Exception:
        pass
    norm_root = os.path.normcase(os.path.abspath(root)) + os.sep
    if os.path.normcase(out_dir + os.sep).startswith(norm_root):
        return None
    try:
        return tempfile.mkdtemp(prefix=SAVE_PREFIX, dir=root)
    except OSError as exc:
        logger.warning("Could not make a folder in the working folder %s "
                       "(%s); saving beside the output instead.", root, exc)
        return None


def _deliver(work_path, final_path, progress_cb=None, cancel_cb=None):
    """Bring a save finished in the Working folder to where it was asked for.

    On the same drive it is a rename, instant and all-or-nothing.  Across
    drives it is a copy - to a temporary name beside the destination, renamed
    only once complete - so a copy that fails or is cancelled part-way never
    leaves a short file under the real name.  If the copy fails the saved
    file is left in the working folder and the error says where, rather than
    throwing away what may have been an hour's encode.
    """
    try:
        same = (os.stat(os.path.dirname(work_path)).st_dev
                == os.stat(os.path.dirname(os.path.abspath(final_path))).st_dev)
    except OSError:
        same = False
    if same:
        try:
            os.replace(work_path, final_path)
            logger.info("Moved the finished file from the working folder "
                        "to %s.", final_path)
            return
        except OSError as exc:
            logger.info("Rename from the working folder failed (%s); "
                        "copying instead.", exc)

    part = final_path + ".snipwright-part"
    total = os.path.getsize(work_path) or 1
    done = 0
    started = time.perf_counter()
    last_pct = -1
    try:
        with open(work_path, "rb") as src, open(part, "wb") as dst:
            while True:
                if cancel_cb is not None and cancel_cb():
                    raise _Cancelled()
                chunk = src.read(16 * 1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
                done += len(chunk)
                pct = min(100, int(done * 100 / total))
                if progress_cb is not None and pct != last_pct:
                    last_pct = pct
                    progress_cb({"percent": pct, "phase": "move"})
        os.replace(part, final_path)
    except _Cancelled:
        _safe_remove(part)
        raise
    except OSError as exc:
        _safe_remove(part)
        logger.error("Copying the finished file to %s failed: %s. It is "
                     "still in the working folder: %s",
                     final_path, exc, work_path)
        raise ExportError(
            "The file was saved, but copying it to %s failed: %s\n\n"
            "It is still in the working folder:\n%s"
            % (os.path.dirname(os.path.abspath(final_path)),
               exc.strerror or exc, work_path))
    _safe_remove(work_path)
    secs = time.perf_counter() - started
    logger.info("Copied the finished file from the working folder to %s "
                "(%.1f GB in %.0fs).", final_path, done / 1024.0 ** 3, secs)


def _export_ranges(
        source_path,
        out_path,
        keep_ranges,
        frame_index,
        out_format="match",
        progress_cb=None,
        cancel_cb=None,
        rebuild_audio=True,
        audio_mode="copy",
        audio_bitrate=0,
        aspect="source",
        crop_mode="none",
        crop=(0, 0, 0, 0),
        resize=(0, 0),
        video_mode="copy",
        encoder_preset="faster",
        encoder_crf=None,
        encoder_gop_seconds=None,
        audio_sync_ms=0,
        downmix="keep",
        level_mode="none",
        level_value=0.0,
        markers=None,
        summary_label=None,
        summary_compact=False,
        final_path=None,
):
    """Cut and export the kept ranges.

    rebuild_audio: when the source audio can't be stream-copied from a
    mid-stream cut (notably aac_latm), the interactive path rebuilds it by
    re-encoding from source.  The batch passes rebuild_audio=False instead, so
    such a file is reported back (audio_needs_repair) and held for a Quick
    Stream Fix rather than cut unattended with re-encoded (and possibly
    out-of-sync) audio.

    audio_mode/audio_bitrate: a profile may force the audio to be re-encoded to
    AAC ("aac", with audio_bitrate kbps or 0 for automatic) instead of the
    default lossless broadcast copy ("copy").  Re-encoded AAC is the
    universally-compatible option for streams whose LATM copy some players
    reject (e.g. Channel 4 HD in .mkv).

    aspect: a profile may override the display aspect ratio ("4:3" / "16:9";
    "source" leaves it untouched).  Applied losslessly as the video is cut -
    the pixels are never re-encoded for it, only the aspect signalling changes - so a 16:9-flagged 4:3 recording can be set right.

    final_path: where the finished file is going, when out_path is in the
    Working folder (export_ranges() moves it there afterwards).  Used for
    what is logged and reported, so the log names the file the person asked
    for rather than a working name.
    """
    shown_path = final_path or out_path
    if not keep_ranges:
        raise ExportError("No segments to export.")

    # Never onto the recording itself.  Opening it as the output empties it
    # while the cut reads it, and the failure clean-up below then deletes
    # "the output" - the recording.  Every caller's dialog refuses this too;
    # this is the backstop for any route that does not (an export handed to
    # the Batch Manager keeps the path it was given).
    from utils.same_file import is_same_file
    if is_same_file(shown_path, source_path):
        raise ExportError(
            "The output is the recording being saved from, so it cannot be "
            "saved over. Choose another name or folder.")

    # Bound at function scope: the repair runs inside the cut block, and the
    # summary that reads it is outside.
    audio_repair_note = None

    missing = [t for t in ("ffmpeg", "ffprobe") if shutil.which(t) is None]
    if missing:
        raise ExportError(
            "%s could not be found. Install ffmpeg, or set the path in "
            "Settings > External tools." % " and ".join(missing)
        )

    source = MediaContainer(source_path)
    n_audio = len(source.audio_tracks)
    # "No audio" is handled by never offering the tracks to the cutter, rather
    # than by stripping them afterwards.  Everything downstream keys off
    # n_audio - which tracks smartcut passes through, whether a rebuild is
    # needed, what mkvmerge is told to mux, and how many tracks the summary
    # reports as dropped - so zeroing it here means one change instead of a
    # special case in each of them.  It also makes the drop deliberate: a
    # track never offered cannot be counted as lost.
    silent_output = audio_mode == "none"
    if silent_output:
        logger.info(
            "Profile audio: none - writing a silent file, leaving %d source "
            "track%s behind.", n_audio, "" if n_audio == 1 else "s",
        )
        n_audio = 0
    segments = ranges_to_segments(source, keep_ranges, frame_index)

    fps = frame_index.fps or 25.0

    clock_jumps = _source_clock_jumps(source)
    for split, amount in clock_jumps:
        try:
            at_frame = frame_index.index_of_seconds(split)
        except Exception:
            at_frame = -1
        logger.info(
            "Source timestamps jump forward %.3fs near frame %d (%s); the "
            "gap is closed in the output, and times below are shown with "
            "it removed.",
            amount, at_frame,
            _fmt_tc(at_frame / fps, fps) if at_frame >= 0 else "?",
        )

    logger.info(
        "Export start: %s -> %s | %d scene(s), format=%s, fps=%.3f, "
        "audio tracks=%d",
        source_path, shown_path, len(keep_ranges), out_format, fps, n_audio,
    )
    # Record where the output and its working files will be written.  An export
    # that stalls at 0% is almost always a destination problem - a folder that
    # doesn't exist, isn't writable, or is a disconnected network share - and
    # without this the log gives a reader nothing to go on.
    _dest_dir = os.path.dirname(shown_path) or "."
    logger.info(
        "Output folder: %s (exists=%s, writable=%s)",
        _dest_dir, os.path.isdir(_dest_dir), os.access(_dest_dir, os.W_OK),
    )
    if final_path:
        logger.info("Working in the working folder: %s",
                    os.path.dirname(out_path))
    logger.debug("Keep ranges (frames): %s", keep_ranges)

    _log_source_details(source_path)

    # Per-segment boundaries with timecodes, so the log shows exactly where
    # each kept scene begins and ends (the times handed to smartcut).
    for i, ((a, b), (t0, t1)) in enumerate(
            zip(keep_ranges, segments), start=1
    ):
        # With any clock leap before each time taken out, so a recording whose
        # timestamps jump reads as it plays rather than hours out.
        t0 = float(t0) - _jump_between(clock_jumps, float("-inf"), float(t0))
        t1 = float(t1) - _jump_between(clock_jumps, float("-inf"), float(t1))
        logger.info(
            "  scene %d: %s -> %s  (frames %d-%d, %d frames)",
            i, _fmt_tc(t0, fps), _fmt_tc(t1, fps),
            a, b, b - a + 1,
        )

    # Chapter marks must land where the cuts ACTUALLY land.  smartcut cuts on
    # the stream's real timestamps, so the chapter positions have to be built
    # from those same timestamps - not from frame counts.  On field-coded HD
    # the per-frame spacing isn't a uniform 1/fps, so (b-a+1)/fps drifts from
    # real time and the marks creep later with every scene (and jump across an
    # ad-break PTS discontinuity).  Using the index's real seconds keeps every
    # mark on its join.  For progressive sources the two are identical.
    def _segment_duration(a, b):
        try:
            # Real span of frames a..b inclusive: from a's timestamp to the
            # timestamp of the frame after b (its true end).  A leap in the
            # source clock inside the span is not playing time, and left in
            # it put every later chapter mark hours out.
            start_s = frame_index.seconds_of(a)
            if b + 1 < frame_index.frame_count:
                end_s = frame_index.seconds_of(b + 1)
            else:
                end_s = frame_index.seconds_of(b) + (1.0 / fps)
            return end_s - start_s - _jump_between(clock_jumps, start_s, end_s)
        except Exception:
            return (b - a + 1) / fps

    segment_durations = [_segment_duration(a, b) for a, b in keep_ranges]

    # The user's own chapter marks (the A key), moved into output time.  Marks
    # that fall in cut material have nowhere to land and are dropped, which is
    # worth saying: a mark placed in an advert quietly vanishing looks like a
    # fault otherwise.
    chapter_marks = _marks_in_output(
        markers, keep_ranges, frame_index, segment_durations, clock_jumps
    )

    if markers:
        logger.info(
            "Chapter marks: %d of %d kept (%d fell in cut material)",
            len(chapter_marks), len(markers), len(markers) - len(chapter_marks),
        )

    if progress_cb is not None:
        progress_cb({
            "percent": 0,
            "phase": "copy",
            "scene": 1,
            "total_scenes": len(keep_ranges),
        })

    # Set when the profile asks for an audio adjustment and it actually
    # succeeded.  A failure leaves the cut intact, but the user asked for
    # something and did not get it - the summary has to say so rather than
    # reporting an unqualified success.
    audio_adjust_ok = None

    # "match" means "the same container as the source", and that has to be
    # resolved to a real one.  Treating it as though it were always MPEG-TS
    # meant a Matroska source produced an MPEG-TS file carrying an .mkv name -
    # playable, but mislabelled, and with no chapters, because chapters are
    # written during the Matroska mux that never ran.
    if out_format == "match":
        by_ext = {".mkv": "mkv", ".mp4": "mp4", ".m4v": "mp4", ".mov": "mp4"}
        resolved = by_ext.get(os.path.splitext(out_path)[1].lower())
        if resolved:
            logger.info(
                "Match Source: writing %s to suit the destination's %s "
                "extension.", resolved.upper(),
                os.path.splitext(out_path)[1],
            )
            out_format = resolved
        else:
            # FFmpeg picks the muxer from the extension, and some have none -
            # Tvheadend's .bin, say.  Without this the cut got as far as the
            # mux and then failed with a misleading "may need repairing".
            from utils.media_ext import writable_extension
            ext = os.path.splitext(out_path)[1]
            if ext and writable_extension(ext) != ext:
                raise ExportError(
                    "Snipwright can't write a %s file. Save it as .ts "
                    "instead - the recording is a transport stream whatever "
                    "its name says." % ext)

    want_mkv = out_format == "mkv"
    want_mp4 = out_format == "mp4"
    needs_temp_ts = want_mkv or want_mp4

    # A cut for .mkv or .mp4 is written to a transport stream first, and a
    # transport stream can carry only DVB subtitles.  A recording off the air
    # is fine; anything from a disc is not, and its subtitles used to vanish
    # in the intermediate with nothing said about it.  Matroska holds them
    # all, so where the source carries subtitles a .ts cannot, an .mkv output
    # is cut to an .mkv instead.  A broadcast recording takes exactly the
    # path it always did.
    # Worked out for every format, not just the ones with an intermediate: a
    # .ts output cannot hold a disc's subtitles either, and that is worth
    # saying rather than dropping them quietly.
    source_subs = _subtitle_codecs(source_path)
    # An MP4's text subtitles (mov_text - PlayOn Home's captions) are not
    # cut at all: they are re-timed and added to the finished .mp4 or .mkv
    # afterwards (_carry_text_subtitles), so they neither need nor want the
    # Matroska intermediate, which cannot hold mov_text either.  A .ts
    # cannot hold text subtitles, so there they are reported as lost.
    carry_text = needs_temp_ts and any(c in _CARRIED_TEXT_SUBS
                                       for c in source_subs)
    foreign_subs = [c for c in source_subs if c not in TS_SUBTITLE_CODECS
                    and not (needs_temp_ts and c in _CARRIED_TEXT_SUBS)]
    temp_ext = ".tmp.ts"
    if foreign_subs and want_mkv:
        temp_ext = ".tmp.mkv"
        logger.info(
            "Cutting to a Matroska intermediate: the recording's %s "
            "subtitle(s) cannot be carried through a transport stream.",
            ", ".join(sorted(set(foreign_subs))),
        )
    # Nor can a transport stream carry VP9 or AV1 - YouTube's picture
    # formats.  Cut through one, a VP9 video came out with a video track and
    # not a single readable frame, and the export blamed a damaged recording
    # and sent the user to Quick Stream Fix, which could not help (2026-10-17).
    # Matroska carries both, so they are cut to an .mkv intermediate whatever
    # the output - the .mp4 is made from it just as from a .ts.
    vcodec = ""
    try:
        vcodec = (source.video_stream.codec_context.name or "").lower()
    except Exception:
        pass
    if needs_temp_ts and vcodec and vcodec not in TS_VIDEO_CODECS:
        temp_ext = ".tmp.mkv"
        logger.info(
            "Cutting to a Matroska intermediate: %s video cannot be carried "
            "through a transport stream.", vcodec.upper())
    cut_target = out_path + temp_ext if needs_temp_ts else out_path

    start_time = time.perf_counter()

    success = False
    aspect_stamp = None         # sets a 4:3/16:9 override for .ts/.mp4
    cover_source = source_path  # the real file, whatever is cut below
    # The programme's title and description, for an .mkv or .mp4.  A joiner
    # scene piece is skipped: it is an intermediate, and its scenes may come
    # from different programmes.
    programme = None
    if (want_mkv or want_mp4) and not summary_compact:
        programme = _programme_details_for(source_path, keep_ranges,
                                           frame_index)
    try:
        # A 4:3/16:9 override is set in the video itself for .ts and .mp4, as
        # the frames are cut (smartcut/aspect_stamp.py).  .mkv sets it on the
        # container at mux time, so it is left alone here.
        if not want_mkv and aspect not in (None, "", "source"):
            ctx = source.video_stream.codec_context
            aspect_stamp = AspectStamp(aspect, vcodec, ctx.width, ctx.height,
                                       source.video_stream)
            logger.info("Setting the display aspect to %s as the video is "
                        "cut.", aspect)

        audio_drop_reason = {}
        audio_written = _run_smartcut(
            source_path, cut_target, segments, n_audio, keep_ranges, fps,
            progress_cb=progress_cb, cancel_cb=cancel_cb,
            source_interlaced=getattr(frame_index, "interlaced", None),
            # Hand over the container built above rather than have it walk the
            # whole file a second time.
            media_container=source,
            drop_reason=audio_drop_reason,
            aspect_stamp=aspect_stamp,
        )
        # Which SOURCE audio track each of the cut's tracks is, in order -
        # kept up to date through every step below that can leave a track out
        # or rebuild the set, so the language and audio-description flags are
        # put back on the right tracks (see _source_audio_meta).
        audio_sources = audio_drop_reason.get("kept")

        #
        # Verify the cut actually produced video.  smartcut can occasionally
        # write a structurally-broken file while reporting success; never let
        # that masquerade as a good export.
        #

        if progress_cb is not None:
            progress_cb({
                "percent": 99,
                "phase": "verify",
                "scene": len(keep_ranges),
                "total_scenes": len(keep_ranges),
            })

        if cut_target.lower().endswith(".ts"):
            _pad_tiny_ts(cut_target)
        produced = _count_output_frames(cut_target)
        expected = sum(b - a + 1 for a, b in keep_ranges)

        if produced == 0:
            raise ExportError(
                "Export produced no readable video: the output file has a "
                "video track but nothing in it, so it has not been saved. "
                "This normally means the recording itself is damaged - a "
                "signal dropout or an interrupted capture. Quick Stream Fix "
                "rebuilds the timestamps and often recovers it: run it on the "
                "source, then re-open and export."
            )

        # Done on the cut itself, before any later step repacks or re-encodes
        # it, because this is where frames can be lost.
        check_start = time.perf_counter()
        frames_lost, lost_at = lost_frames(
            cut_target, source_path, frame_index, keep_ranges, fps,
            cancel_cb=cancel_cb)
        logger.info("Frame check: %d frame(s) lost (%.1fs).", frames_lost,
                    time.perf_counter() - check_start)

        # An .mkv is built from the cut in several further steps - the audio
        # repair, mkvmerge, and ffmpeg if mkvmerge's audio does not decode -
        # and an audio track that carries nothing in the kept section has no
        # sample rate, so every one of them refused the file: "sample rate not
        # set", "Adding MKV chapters failed".  A Channel 4 HD film's
        # audio-description track was silent for the whole film (2026-10-25).
        # The .ts and .mp4 paths already leave such tracks out; the same test
        # is applied here, once, before any of those steps.  The summary
        # reports it as a silent track not carried over, as it does for them.
        # (The AD flag is later matched to tracks by position, so an empty
        # track ahead of a live one would leave a flag off, never misplace it.)
        if want_mkv and not _is_matroska(cut_target):
            dropped_positions = _drop_empty_audio(cut_target,
                                                  cancel_cb=cancel_cb)
            if audio_sources is not None and dropped_positions:
                audio_sources = [src for pos, src in enumerate(audio_sources)
                                 if pos not in dropped_positions]

        # Decide whether the cut audio has to be rebuilt from source.
        #
        # aac_latm (UK DVB H.264 broadcasts) carries its decoder config inline,
        # which used to mean a mid-stream copy was treated as unusable and the
        # whole track was re-encoded on every save.  In practice the config
        # recurs often enough that smartcut's copied audio decodes cleanly, and
        # it can then be kept untouched in every target we support - matching
        # VideoReDo:
        #   * .ts and .mkv copy the audio straight through (lossless);
        #   * .mp4 re-encodes it in _transcode_to_mp4 anyway (the only way in).
        # So the broadcast audio is kept whenever it decodes, and the
        # decode/re-encode-from-source rebuild is now only a fallback for the
        # rare cut whose audio really is undecodable.
        audio_needs_repair = False
        if audio_mode == "aac" and n_audio > 0 and not want_mp4:
            # The profile asks for re-encoded AAC rather than the lossless
            # broadcast copy - the universally-compatible escape hatch (e.g. a
            # hardware player that won't take the Channel 4 LATM-in-MKV
            # wrapper).  Re-encode the cut's audio to plain AAC in place;
            # mkvmerge then stores native A_AAC and the .ts holds standard AAC.
            # (.mp4 already re-encodes audio to AAC in _transcode_to_mp4, so it
            # is left to that path.)  bitrate 0 == automatic.
            rate = audio_bitrate or 0
            logger.info(
                "Profile audio: re-encoding to AAC (%s).",
                "automatic" if not rate else "%d kbps" % rate,
            )
            if not _reencode_cut_audio_to_aac(
                    cut_target, rate, cancel_cb=cancel_cb):
                logger.warning(
                    "In-place AAC re-encode failed; rebuilding audio from "
                    "source instead."
                )
                if rebuild_audio:
                    rebuilt = {}
                    if _rebuild_audio_from_source(
                            cut_target, source_path, segments, n_audio,
                            progress_cb=progress_cb, cancel_cb=cancel_cb,
                            report=rebuilt):
                        audio_sources = rebuilt.get("tracks", audio_sources)
        elif n_audio > 0 and _audio_needs_rebuild(source_path):
            # smartcut's straight copy of some broadcast LATM comes through
            # mistyped and broken: ffprobe reports it as mp3, and neither
            # mkvmerge nor players can read it.  So the copied audio is trusted
            # only when it's still structurally sound AAC (_cut_audio_intact);
            # otherwise it's rebuilt from source - for EVERY container, .mkv
            # included, since mkvmerge can't rescue a copy it can't read either.
            #
            # When the copy IS intact:
            #   * .mkv keeps it untouched - mkvmerge repackages the LATM to
            #     native AAC losslessly WITHOUT decoding, so even a 6-channel
            #     LATM track (which ffmpeg can't stand up for a decode check)
            #     comes through perfectly;
            #   * .ts must hold audio players can actually read, so it keeps the
            #     copy when it decodes, else has mkvmerge relax it to native AAC.
            cut_intact = _cut_audio_intact(cut_target)
            if not cut_intact:
                logger.warning(
                    "smartcut mis-muxed the broadcast audio (it comes through "
                    "mistyped and unreadable); rebuilding it from source."
                )

            if cut_intact and want_mkv:
                logger.info(
                    "Keeping the broadcast audio for the .mkv (mkvmerge "
                    "repackage, verified below)."
                )
            elif cut_intact and _audio_decodes(cut_target):
                # Deliberately vague about what .mp4 will do, because it is
                # not decided here.  This used to promise "re-encoded for
                # .mp4", which is wrong for a broadcast AAC source: the LATM
                # graft has already produced raw AAC that MP4 can carry, so
                # _transcode_to_mp4 copies it untouched and logs "copying the
                # audio as-is (aac)" a moment later - a flat contradiction in
                # the same log, and one that made a correct, fast export look
                # as though it had skipped work it should have done.  Only
                # formats MP4 cannot carry, such as mp2, are re-encoded.
                logger.info(
                    "Cut audio decodes cleanly; keeping the broadcast audio - "
                    "no rebuild needed."
                )
            elif cut_intact and (not want_mp4) and _have_mkvmerge() and \
                    _relax_ts_audio_via_mkvmerge(
                        cut_target, _mkvmerge_exe(), cancel_cb=cancel_cb):
                # .ts whose copied audio players can't read (e.g. 6-channel
                # LATM): repackage it to readable native AAC losslessly via
                # mkvmerge - no re-encode, samples stay bit-identical.
                logger.info(
                    "Repackaged the .ts audio to readable native AAC via "
                    "mkvmerge (lossless - no re-encode)."
                )
            elif rebuild_audio:
                # The copied audio can't be trusted (smartcut mis-muxed the
                # broadcast LATM, or it won't decode and mkvmerge can't relax
                # it).  First try to keep it LOSSLESS by grafting the source's
                # own audio packets for the kept ranges onto the video - copied,
                # never re-encoded, exactly as VideoReDo cuts audio.  Only if
                # that can't produce usable audio do we fall back to the lossy
                # decode/re-encode rebuild.
                audio_needs_repair = True
                grafted = _graft_source_audio(
                    cut_target, source_path, segments, n_audio,
                    progress_cb=progress_cb, cancel_cb=cancel_cb,
                )
                # _graft_source_audio returns the number of tracks it grafted
                # (0 on failure).  Acceptance:
                #   * a single track keeps the established behaviour - .mkv on
                #     faith (mkvmerge repackages even a 6-channel LATM track
                #     ffmpeg can't stand up for a decode check), .ts only when
                #     it decodes;
                #   * more than one track must have EVERY track decode, for both
                #     containers, so a mis-synced or mangled secondary track
                #     (e.g. audio description) can never ship - it falls back to
                #     the re-encode rebuild instead, exactly as multi-track did
                #     before the graft learned to handle it.
                if grafted > 1:
                    graft_ok = _has_audio(cut_target) and \
                        _all_audio_tracks_decode(cut_target)
                else:
                    graft_ok = grafted and _has_audio(cut_target) and \
                        (want_mkv or _audio_decodes(cut_target))
                if graft_ok:
                    logger.info(
                        "Kept the broadcast audio losslessly via the source "
                        "graft (copied, no re-encode)."
                    )
                    audio_needs_repair = False
                    ok = False  # skip the re-encode rebuild below
                else:
                    if grafted:
                        logger.warning(
                            "Grafted audio did not come through cleanly; "
                            "falling back to the re-encode rebuild."
                        )
                    # Fallback: rebuild by re-encoding from source, as VideoReDo
                    # does.  smartcut's segment times are on the same zero-based
                    # timeline ffmpeg's atrim/-ss select on, so they pass through
                    # unchanged; the container origin is logged as a diagnostic.
                    audio_offset = _source_start_seconds(source_path)
                    logger.warning(
                        "Rebuilding all %d audio track(s) from source "
                        "(container origin %.3fs)."
                        % (n_audio, audio_offset)
                    )
                    rebuilt = {}
                    ok = _rebuild_audio_from_source(
                        cut_target, source_path, segments,
                        n_audio,
                        progress_cb=progress_cb,
                        cancel_cb=cancel_cb,
                        report=rebuilt,
                    )
                    if ok:
                        audio_sources = rebuilt.get("tracks", audio_sources)
                if ok and _has_audio(cut_target):
                    logger.info("Audio rebuild succeeded.")
                    # Optional, off by default: confirm the rebuilt audio still
                    # lines up with the source at the first cut and log the
                    # measured offset.  Adds a couple of seconds, so it's gated
                    # on the 'verify_audio_sync' setting.
                    try:
                        from config.loader import ensure_config
                        _verify = bool(
                            ensure_config()
                            .get("settings", {})
                            .get("verify_audio_sync", False)
                        )
                    except Exception:
                        _verify = False
                    if _verify and segments:
                        _verify_audio_sync(
                            cut_target, source_path, float(segments[0][0]),
                        )
                    # Repaired in place - no Quick Stream Fix needed.
                    audio_needs_repair = False
                elif audio_needs_repair:
                    logger.warning(
                        "Audio rebuild did not yield readable audio; "
                        "leaving the job to be held for a Quick Stream Fix."
                    )
            else:
                # Undecodable, and the caller asked us not to rebuild: leave it
                # flagged so the batch holds the job for a Quick Stream Fix.
                audio_needs_repair = True
                logger.info(
                    "Cut audio is undecodable; skipping rebuild on request."
                )

        # Audio delay, surround downmix and loudness processing, applied to the
        # cut intermediate while it still exists - every output format is
        # derived from it below,
        # so doing it here means the adjustment holds for .ts, .mkv and .mp4
        # alike.  A failure leaves the cut untouched: a sync tweak is not worth
        # losing a good export over.
        if (audio_sync_ms or downmix == "stereo"
                or level_mode != "none") and audio_written > 0:
            if cancel_cb is None or not cancel_cb():
                try:
                    audio_adjust_ok = _apply_audio_adjustments(
                        cut_target, sync_ms=audio_sync_ms, downmix=downmix,
                        audio_bitrate=audio_bitrate, level_mode=level_mode,
                        level_value=level_value, progress_cb=progress_cb,
                        cancel_cb=cancel_cb,
                    )
                except Exception:
                    logger.exception(
                        "Audio adjustment raised; keeping the cut as it was."
                    )
                    audio_adjust_ok = False

        # A cut whose audio changes channel configuration cannot be copied
        # into .mkv or .mp4, which hold one configuration per track.  Repair
        # the few frames that disagree rather than re-encode the whole track.
        #
        # The repair substitutes payloads packet by packet and carries every
        # timestamp across untouched, so the gaps a broadcast recording
        # legitimately contains survive it - 1,093 ms of them in the test cut,
        # 2,624 ms in the full recording.  The earlier route rebuilt the track
        # as an elementary stream, which regenerated those timestamps on a
        # uniform grid and closed every gap; that is what made the audio drift
        # progressively out of sync, and it is why nothing here writes a
        # timestamp.  Measured drift against a lossless .ts reference on real
        # damaged material: 2 ms over seventeen minutes.
        if AUDIO_REPAIR_ENABLED and (want_mkv or want_mp4) and n_audio > 0:
            audio_repair_note = _repair_audio_configs(
                cut_target, cancel_cb=cancel_cb, progress_cb=progress_cb)

        # The display aspect, if any, was set during the cut for .ts/.mp4;
        # .mkv sets it on the container in the mux below.
        # Two buckets for the completion dialog (VRD-style): genuine problems
        # shown plainly at the top, and brief "* ..." footnotes below the
        # figures.  Each is a (short label, full explanation) pair: the dialog
        # shows "<label> - see logs", while the log's completion summary
        # spells the full explanation out inline.
        #
        # Declared HERE, above the format branches, and not next to the
        # summary that reads them.  Two separate faults came from that: an
        # audio adjustment that failed raised UnboundLocalError instead of
        # reporting itself, and so did the MP4 audio census when it was added.
        # Anything that can report a problem needs these to exist first.
        errors = []   # (label, full) - serious; shown at the top of the dialog
        notes = []    # (label, full) - informational; shown as "* ..." notes

        # Subtitles the chosen format cannot hold.  An .mkv takes them all
        # (the cut is routed through a Matroska intermediate above); .mp4 and
        # .ts cannot carry a disc's PGS or a file's SubRip, and used to drop
        # them without a word.  Say so instead.
        #
        # An .mp4 cannot hold a broadcast's own DVB subtitles or teletext
        # either.  Those were left out of this note, so every .mp4 made from
        # a recording lost its subtitles with the summary saying only
        # "Subtitles: None" - the one silent loss left in the exporter.
        # Subtitle streams the cutter could not copy at all - left out
        # rather than failing the export (smartcut/smart_cut.py).
        uncopyable = list(getattr(source, "dropped_subtitles", None) or [])
        if carry_text:
            # A cut through a Matroska intermediate (VP9 or AV1 video) meets
            # the mov_text track and leaves it out; it is added afterwards
            # instead, and reported there if that fails.
            uncopyable = [(i, r) for i, r in uncopyable
                          if not (0 <= i < len(source_subs)
                                  and source_subs[i] in _CARRIED_TEXT_SUBS)]
        if uncopyable:
            notes.append((
                counted(len(uncopyable), *_NOTE_SUBS_UNCOPYABLE),
                "The recording carries %d subtitle track%s Snipwright could "
                "not copy, so %s left out and the rest of the export went "
                "ahead: %s."
                % (len(uncopyable), "s" if len(uncopyable) > 1 else "",
                   "they were" if len(uncopyable) > 1 else "it was",
                   "; ".join(r for _i, r in uncopyable)),
            ))

        lost_subs = list(foreign_subs) if not want_mkv else []
        if want_mp4:
            lost_subs += [c for c in source_subs if c in TS_SUBTITLE_CODECS]
        if lost_subs:
            kinds = ", ".join(sorted({_SUBTITLE_NAMES.get(c, c)
                                      for c in lost_subs}))
            plural = "s" if len(lost_subs) > 1 else ""
            # Matroska takes DVB, PGS and SubRip; teletext is the one kind
            # an .mkv will not keep either, so do not promise it there.
            if "dvb_teletext" in lost_subs:
                advice = ""
            elif any(c in _CARRIED_TEXT_SUBS for c in lost_subs):
                # Only a .ts gets here with them: the .mp4 and .mkv saves
                # carry an MP4's text subtitles (_carry_text_subtitles).
                advice = " Save as .mp4 or .mkv to keep them."
            else:
                advice = " Export to .mkv instead and they are kept."
            notes.append((
                counted(len(lost_subs), *_NOTE_SUBS_LOST),
                # "Snipwright does not write", not "has no place for": an
                # .mp4 does hold TEXT subtitles (mov_text) - Snipwright just
                # does not convert a file's SubRip into them, by choice.  The
                # broadcast and disc kinds it does meet are pictures, which
                # an .mp4 cannot hold at all; the sentence is true of both.
                "The recording carries %s subtitle%s, which Snipwright does "
                "not write to a %s file.%s"
                % (kinds, plural, os.path.splitext(out_path)[1] or out_format,
                   advice),
            ))
            if summary_compact:
                # A joiner scene piece: always a .ts, so a disc's PGS cannot
                # go in it.  The old "MATCH cannot carry this recording's
                # hdmv_pgs_subtitle" read as the join having lost them; every
                # join - copied or re-encoded - reads PGS from the recording
                # itself and converts it to DVB, and names anything else it
                # cannot carry in its own summary.
                logger.info(
                    "Joiner scene piece: its %s subtitles cannot go in the "
                    "intermediate .ts; the join converts a disc's subtitles "
                    "(Blu-ray or DVD) to DVB from the recording itself.", kinds,
                )
            else:
                logger.warning(
                    "%s output: Snipwright does not write this recording's "
                    "%s subtitle(s) to it; they are not in the output.",
                    os.path.splitext(out_path)[1].lstrip(".").upper()
                    or out_format.upper(), kinds,
                )

        audio_repackaged = False
        if want_mkv:
            audio_repackaged = _write_mkv_chapters(
                cut_target, out_path, segment_durations,
                aspect=aspect, cancel_cb=cancel_cb, progress_cb=progress_cb,
                ad_source=source_path,
                extra_marks=chapter_marks,
                problems=errors,
                audio_sources=audio_sources,
            )
            _note_mkv_teletext(source_path, source_subs, out_path, notes)
        elif want_mp4:
            #
            # MP4 can't hold broadcast audio (LATM AAC / MP2) or SD MPEG-2
            # video, so convert the cut .ts into MP4 (audio -> AAC always;
            # video copied when it's H.264/HEVC, else re-encoded to H.264).
            #
            video_codec = getattr(frame_index, "codec", None)
            interlaced = getattr(frame_index, "interlaced", False)

            # The phase is no longer decided here.  Whether the audio is
            # re-encoded or copied is settled inside _transcode_to_mp4, after
            # it has looked at the codecs, so it announces the phase itself
            # rather than have this guess from the video codec alone and get
            # it wrong for every repaired recording.
            mp4_args = dict(
                segment_durations=segment_durations,
                extra_marks=chapter_marks,
                audio_sources=audio_sources,
                total_seconds=sum(segment_durations),
                progress_cb=progress_cb,
                cancel_cb=cancel_cb,
                ad_source=source_path,
                drop_audio=silent_output,
                details=programme,
            )
            # The source's cover picture goes in during this conversion; see
            # _carry_cover_picture, which reports on it afterwards.
            mp4_cover = None
            if not summary_compact:
                covers = _cover_pictures(cover_source)
                if covers and covers[0][1] in _MP4_COVER_CODECS:
                    mp4_cover = (cover_source, covers[0][0])
            try:
                _transcode_to_mp4(cut_target, out_path, video_codec,
                                  interlaced, cover=mp4_cover, **mp4_args)
            except ExportError as exc:
                if not mp4_cover:
                    raise
                # A cover picture is not worth losing the export over.
                logger.warning(
                    "MP4 conversion failed with the cover picture; trying "
                    "again without it. %s", exc)
                _transcode_to_mp4(cut_target, out_path, video_codec,
                                  interlaced, **mp4_args)

            # MP4 repackages the audio too - broadcast AAC's configuration
            # moves out of the per-frame headers and into the container - so
            # it can lose frames in the same way MKV can.  Only MKV was ever
            # checked, on the reasoning that mkvmerge does the more drastic
            # transformation, which is true and is not the same as MP4 being
            # safe.  The census costs about a tenth of a second, so there is
            # no case for checking one and not the other.
            #
            # The census only, not the full decode: the decode is worth its
            # twenty seconds where a repackage is known to produce silent
            # files, and there is no such history here.
            if not silent_output and cut_target != out_path:
                if not _audio_census_ok(out_path, cut_target,
                                        cancel_cb=cancel_cb):
                    errors.append((
                        NoteText(_NOTE_MP4_NO_AUDIO),
                        "The MP4 was written but its audio is nearly empty "
                        "compared with the cut it was built from - see the "
                        "log for the frame counts. The .ts or .mkv output "
                        "from the same cut should be sound.",
                    ))
        else:
            # Plain .ts delivery (cut_target IS out_path).  Fix the packet
            # interleaving smartcut leaves at seams; without this, players
            # with small demux buffers (Kodi, VLC) can lose audio for tens of
            # seconds after a cut.  MKV goes through mkvmerge and MP4 through
            # the transcode above, both of which re-interleave inherently.
            if cancel_cb is None or not cancel_cb():
                _finalise_ts_audio_meta(out_path, ad_source=source_path,
                                        progress_cb=progress_cb,
                                        audio_sources=audio_sources)

        if progress_cb is not None:
            progress_cb({
                "percent": 100,
                "phase": "done",
                "scene": len(keep_ranges),
                "total_scenes": len(keep_ranges),
            })

        success = True

    finally:
        if needs_temp_ts and cut_target != out_path and \
                os.path.exists(cut_target):
            os.remove(cut_target)
        if not success:
            # Aborted or failed part-way: don't leave a partial final file (or
            # an mp4 ".part") sitting on disk.
            for p in (out_path, out_path + ".part", out_path + ".tmp.ts",
                      out_path + ".tmp.mkv"):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass

    # Pixel crop - the one non-lossless step.  It runs last, on the finished
    # file, so it's independent of the container/audio/aspect handling above: the
    # black bars are simply re-encoded away.  The same pass also re-encodes the
    # video to HEVC when a profile asks for a smaller file (video_mode="hevc") -
    # crop and HEVC share one encode, so a cropped HEVC output is a single pass.
    # Only when the cut itself succeeded; any failure keeps the previous file.
    reencode_hevc = video_mode == "hevc"
    # A picture size to fit, from the profile; (0, 0) keeps the source's.
    # Resizing shares the same single encode as the crop and HEVC, and runs
    # after the crop, so "take the bars off, then make it 720p" does that.
    try:
        want_resize = (int(resize[0]) > 0 and int(resize[1]) > 0)
    except (TypeError, ValueError, IndexError):
        want_resize = False
    # Set when a requested re-encode didn't happen, so the caller can say so
    # rather than presenting a source-codec file as the finished article.
    recode_failed = False
    if success and (crop_mode in ("auto", "fixed") or reencode_hevc
                    or want_resize):
        tmp_re = None
        try:
            from export import crop as _crop
            cw, ch = _crop.source_dimensions(out_path)
            field_order = _crop.source_field_order(out_path)
            interlaced = field_order in ("tt", "bb")
            rect = None
            if crop_mode in ("auto", "fixed"):
                if crop_mode == "auto":
                    edges = _crop.detect_crop(out_path, cw, ch)
                else:
                    edges = (tuple(crop) + (0, 0, 0, 0))[:4]
                if cw and ch and any(edges):
                    candidate = _crop.even_rect(
                        cw, ch, *edges, interlaced=interlaced
                    )
                    if (candidate[0], candidate[1]) != (cw, ch):
                        rect = candidate
            # The size the picture comes out at, worked out from what is left
            # after the crop.  A size that is already the source's (with square
            # pixels) needs no scaling - and, with nothing else asked for, no
            # re-encode either, so the export stays lossless.
            scale = None
            if want_resize:
                in_w, in_h = (rect[0], rect[1]) if rect else (cw, ch)
                in_sar = _crop.source_sar(out_path)
                fitted = _crop.fit_size(in_w, in_h, in_sar, resize)
                if fitted is None:
                    logger.warning(
                        "Resize to %sx%s skipped: the picture size of the "
                        "cut could not be read.", resize[0], resize[1])
                elif (fitted == (in_w, in_h)
                        and abs(in_sar - 1.0) < 0.001):
                    logger.info(
                        "Resize to fit %dx%d: the picture is already %dx%d, "
                        "so it was left as it is.",
                        int(resize[0]), int(resize[1]), in_w, in_h)
                else:
                    scale = fitted
            # Re-encode when we have a crop or a resize to apply, or HEVC was
            # requested.
            if rect is not None or scale is not None or reencode_hevc:
                # When HEVC was asked for, encode HEVC.  Otherwise this is a
                # crop on a profile set to copy the video: the user did not ask
                # to change codec, so keep the one the source already used.
                # Defaulting to H.264 turned an HEVC recording into H.264 - a
                # bigger file for the same picture, and for a 10-bit source it
                # meant the High 10 profile, which fewer players will decode
                # than the HEVC it started as.
                if reencode_hevc:
                    codec = "libx265"
                else:
                    src_codec = _crop.source_codec(out_path)
                    codec = "libx265" if src_codec == "hevc" else "libx264"
                    if src_codec == "hevc":
                        logger.info(
                            "Cropping an HEVC recording: re-encoding as HEVC "
                            "rather than H.264, to keep the codec it came in."
                        )
                if reencode_hevc:
                    phase = "encode"
                elif rect is not None:
                    phase = "crop"
                else:
                    phase = "resize"
                n_scenes = len(keep_ranges)

                def _reenc_progress(pct):
                    if progress_cb is not None:
                        progress_cb({
                            "percent": pct, "phase": phase,
                            "scene": n_scenes, "total_scenes": n_scenes,
                        })

                _reenc_progress(0)
                ext = os.path.splitext(out_path)[1]
                tmp_re = out_path + ".reenc.tmp" + ext
                cap_kbps = _crop.target_cap_kbps(out_path)
                if scale is not None:
                    # The bitrate ceiling is the source's own budget, which is
                    # right for a smaller picture but would starve a larger
                    # one.  Raise it in step with the pixel count when
                    # enlarging; never lower it, so a downscale keeps all the
                    # room it had.
                    in_w, in_h = (rect[0], rect[1]) if rect else (cw, ch)
                    if in_w and in_h:
                        growth = (scale[0] * scale[1]) / float(in_w * in_h)
                        if growth > 1.0:
                            cap_kbps = int(cap_kbps * growth)
                    if interlaced:
                        logger.info(
                            "Resizing an interlaced recording: deinterlacing "
                            "it, since scaling would blend the fields.")
                ok = _crop.crop_reencode(
                    out_path, tmp_re, rect,
                    scale=scale,
                    codec=codec,
                    preset=encoder_preset,
                    crf=encoder_crf,
                    gop_seconds=encoder_gop_seconds,
                    cap_kbps=cap_kbps,
                    fps=_crop.source_fps(out_path),
                    field_order=field_order,
                    total_seconds=_crop.source_duration(out_path),
                    progress_cb=_reenc_progress,
                    cancel_cb=cancel_cb,
                )
                if (ok and os.path.exists(tmp_re)
                        and os.path.getsize(tmp_re) > 0):
                    os.replace(tmp_re, out_path)
                    if scale is not None:
                        logger.info(
                            "Resized to %dx%d (re-encoded%s%s).",
                            scale[0], scale[1],
                            ", cropped first" if rect is not None else "",
                            ", HEVC" if reencode_hevc else "",
                        )
                    elif reencode_hevc and rect is not None:
                        logger.info(
                            "Cropped to %dx%d and re-encoded to HEVC.",
                            rect[0], rect[1],
                        )
                    elif reencode_hevc:
                        logger.info("Re-encoded video to HEVC.")
                    else:
                        logger.info(
                            "Cropped to %dx%d (re-encoded).", rect[0], rect[1]
                        )
                else:
                    _safe_remove(tmp_re)
                    # A cancelled encoder is killed, so it exits non-zero and
                    # looks exactly like a failure from here.  Ask whether the
                    # user pulled the plug before concluding anything, because
                    # the two need opposite handling: a cancellation abandons
                    # the whole export, while a real failure keeps what was
                    # already cut.
                    if cancel_cb is not None and cancel_cb():
                        raise _Cancelled()
                    # A genuine failure.  The file already at out_path is the
                    # finished cut in the SOURCE codec, not what was asked for,
                    # so this must not pass for success further up.
                    recode_failed = True
                    logger.warning(
                        "Finishing re-encode failed; kept the previous output "
                        "- it is NOT in the requested codec."
                    )
        except _Cancelled:
            if tmp_re:
                _safe_remove(tmp_re)
            # The cut itself had already finished and written to out_path, so
            # the earlier cleanup (which only fires when the cut fails) has
            # been and gone.  Abandoning the export here has to remove it: a
            # cancelled HEVC job would otherwise leave the source-codec cut
            # sitting under the name the finished file was going to have.
            _safe_remove(out_path)
            logger.info("Export cancelled during re-encode; output removed.")
            raise
        except Exception as exc:
            recode_failed = True
            logger.warning(
                "Finishing re-encode error (%s); kept the previous output "
                "- it is NOT in the requested codec.", exc
            )

    # An MP4's text subtitles, re-timed to the kept scenes and added to the
    # finished file - after the re-encode, which would rebuild the file
    # without them, and before the cover picture is checked.
    if carry_text:
        why = _carry_text_subtitles(
            cover_source, out_path, "mkv" if want_mkv else "mp4",
            keep_ranges, frame_index, fps, segment_durations,
            cancel_cb=cancel_cb,
        )
        if why:
            n_lost = sum(1 for c in source_subs if c in _CARRIED_TEXT_SUBS)
            logger.warning("The recording's MP4 text subtitles were not "
                           "kept: %s.", why)
            notes.append((
                counted(n_lost, *_NOTE_SUBS_LOST),
                "The recording carries MP4 text subtitles, which could not "
                "be added to the %s file: %s."
                % (os.path.splitext(out_path)[1] or out_format, why),
            ))

    # The source's cover picture, last, so it goes into the file in its final
    # form - after the re-encode above, which would otherwise rebuild the file
    # without it.  A joiner scene piece is skipped: it is an intermediate, and
    # the join reports what it keeps.
    if not summary_compact:
        why = _carry_cover_picture(
            cover_source, out_path,
            "mkv" if want_mkv else "mp4" if want_mp4 else "ts",
            cancel_cb=cancel_cb,
        )
        if why:
            logger.warning("The source's cover picture was not kept: %s.", why)
            notes.append((
                NoteText(_NOTE_COVER_LOST),
                "The source has a cover picture, which was not kept: %s."
                % why,
            ))

    # The programme's details on an .mkv, in place and last for the same
    # reason as the cover: a re-encode above rebuilds the file.  An .mp4 had
    # them written during its conversion.
    if programme and want_mkv:
        why = _write_mkv_details(out_path, programme, cancel_cb=cancel_cb)
        if why:
            logger.warning("Programme details were not written: %s.", why)

    # Stop the clock here, after the crop re-encode, so the reported time and
    # frames/sec include it rather than just the fast cut that preceded it.
    elapsed = time.perf_counter() - start_time

    # The rebuild can legitimately drop a track (e.g. an HE-AAC audio-
    # description stream that can't be re-encoded in sync from a mid-stream
    # cut), so the count smartcut first reported can overstate what the
    # finished file actually holds.  Re-read the output so the figures and the
    # "dropped" count are honest about what was written.
    try:
        actual_written = len(_audio_track_info(out_path))
        # No tracks at all could also mean the probe could not read the file.
        # Only believe it when the file can be read for something else - a
        # failed probe used to make the summary report every track dropped
        # (code scan, 2026-11-13).
        if actual_written == 0 and audio_written and \
                not _container_seconds(out_path):
            actual_written = audio_written
    except Exception:
        actual_written = audio_written
    if 0 <= actual_written != audio_written:
        logger.info(
            "Audio tracks in finished file: %d (smartcut wrote %d; %d "
            "track(s) dropped during rebuild).",
            actual_written, audio_written, audio_written - actual_written,
        )
        audio_written = actual_written

    dropped = n_audio - audio_written

    # Which tracks had nothing to contribute in the kept scenes?  Only worth
    # the probe when something actually went missing.
    silent_here = 0
    if audio_adjust_ok is False:
        asked = []
        if audio_sync_ms:
            asked.append("an audio delay")
        if downmix == "stereo":
            asked.append("a surround downmix")
        if level_mode != "none":
            asked.append("loudness processing")
        errors.append((
            NoteText(_NOTE_ADJUST_FAILED),
            "The cut itself is fine, but %s could not be applied to it - see "
            "the log for what ffmpeg reported. The audio in this file is "
            "exactly as it was in the source."
            % (" and ".join(asked) or "the requested audio change"),
        ))

    if dropped > 0:
        try:
            silent_here = len(
                _audio_tracks_silent_in_ranges(source_path, segments)
            )
            if silent_here:
                logger.info(
                    "%d audio track(s) carry no audio within the kept scenes.",
                    silent_here,
                )
        except Exception:
            silent_here = 0

    # Verify the output's LENGTH rather than its packet count.
    #
    # `produced` counts coded pictures.  On a field-coded (PAFF) source that is
    # not the number of displayable frames, and it is not predictable from the
    # source either: the boundary segments are re-encoded progressive, so a
    # field pair in the source becomes one picture in the output.  Predicting
    # it over-counted a Channel 4 HD export by 207 pictures - enough to report
    # a perfectly good file as the wrong length.
    #
    # The old answer was to skip the check entirely whenever the source was
    # field-coded, which left the commonest kind of UK HD recording with no
    # length verification at all: the only thing standing between a silently
    # truncated export and a deleted source was "is it completely empty".
    #
    # Duration sidesteps all of it.  It costs one ffprobe of the container
    # header, it means the same thing for every codec and container, and it is
    # what the user actually cares about.  Measured against the finished file,
    # a Channel 4 HD export came out 161.783s against 161.8s expected, and an
    # MPEG-2 SD one 403.0017s against 403.0s.
    collapsed = len(source.video_frame_times) != frame_index.frame_count
    reported_frames = expected if collapsed else produced
    expected_seconds = (expected / fps) if fps else 0.0
    actual_seconds = _output_duration_seconds(out_path)
    drift = (
        actual_seconds - expected_seconds
        if actual_seconds and expected_seconds else 0.0
    )

    # Probe the finished output up front: its size and audio-packet count feed
    # both the stats table and the no-audio check just below.
    try:
        out_size = os.path.getsize(out_path)
    except OSError:
        out_size = 0
    audio_frames, video_bitrate = _probe_output_extra(out_path)

    #
    # Keep the success message short.  The exact figures (size, duration,
    # frame count) are already in the stats table, so only flag anything worth
    # a glance as a brief asterisked note, VRD-style, rather than a paragraph.
    # (When the log file lands, the full detail can go there instead.)
    #
    # A couple of frames per cut point is normal for smart cutting; anything
    # beyond a second means something was actually lost, and a missing scene
    # would be minutes rather than seconds.
    tolerance_seconds = max(1.0, (2.0 * max(1, len(keep_ranges))) / (fps or 25))

    if audio_repair_note:
        notes.append(audio_repair_note)

    if dropped > 0:
        # Tell a genuinely-dropped HE-AAC (SBR) description track - which can't
        # be cut in sync and is dropped on purpose - from the main audio going
        # missing, which is a real problem.
        try:
            sbr = sum(
                1 for _ch, prof in _audio_track_info(source_path)
                if "he-aac" in (prof or "").lower()
            )
        except Exception:
            sbr = 0
        plural = "s" if dropped != 1 else ""
        try:
            phantom = _empty_audio_tracks(source_path)
        except Exception:
            phantom = 0
        # A track that carries nothing in the kept scenes is the empty case
        # whether or not the muxer also refused it.  Checked here rather than
        # in the branch order below, because "failed" used to win outright and
        # the silent finding - already computed, a few lines up - was
        # discarded: a Charmed export reported "the audio is present in the
        # recording" about a description track that held nothing at all
        # within the programme.  The write failure is a *consequence* of an
        # empty, parameterless track, not an independent loss.
        empty_here = bool(silent_here and dropped <= silent_here)
        if audio_drop_reason.get("failed") and empty_here:
            logger.info(
                "The dropped audio track could not be muxed, but carries no "
                "audio within the kept scenes either - reported as empty "
                "rather than as a fault."
            )

        if audio_drop_reason.get("failed") and not empty_here:
            # Checked before every other branch, but only once the track is
            # known to have held something worth keeping.  The remaining
            # cases all explain a track that was left out on purpose and cost
            # nothing; this one was lost because the export could not write
            # it, and saying "nothing was lost" about that is worse than
            # saying nothing at all.  It is reported as an error rather than
            # a footnote so it appears at the top of the dialog.
            errors.append((
                counted(dropped, *_NOTE_AUDIO_UNWRITTEN),
                "The export could not write %s audio track%s and completed "
                "without %s. This is a fault, not a track that was empty - "
                "the audio is present in the recording. Please report it with "
                "the log, and export to .ts as a workaround if the track "
                "matters to you."
                % ("an" if dropped == 1 else "%d" % dropped, plural,
                   "it" if dropped == 1 else "them"),
            ))
        elif empty_here:
            # Checked first, and deliberately ahead of the SBR case below: a
            # description track is usually both HE-AAC *and* silent across the
            # kept scenes, and the SBR branch used to win, reporting a track
            # that "can't be carried over" when in truth there was nothing in
            # it to carry.  A Top Gear export showed this - the AD track holds
            # audio either side of the programme but none within it.
            notes.append((
                counted(dropped, *_NOTE_AUDIO_SILENT),
                "The recording has %s audio track%s - typically audio "
                "description - that carries no audio at all within the scenes "
                "you kept. There was nothing to copy, so it is not in the "
                "output. Nothing was lost, and the main audio is unaffected."
                % ("an" if dropped == 1 else "%d" % dropped, plural),
            ))
        elif dropped <= sbr:
            # Note that VideoReDo does *not* always drop these - a log from a
            # Channel 4 HD recording shows it carrying an HE-AACv2 description
            # track straight through - so don't claim otherwise here.
            notes.append((
                counted(dropped, *_NOTE_AD_DROPPED),
                "These carry SBR/PS extensions that can't be re-encoded in sync "
                "from a mid-stream cut, so they are dropped on purpose. The "
                "main audio is unaffected.",
            ))
        elif dropped <= sbr + phantom + silent_here:
            # The track is real and carries audio elsewhere in the recording,
            # but nothing at all in the sections kept.  Audio description is
            # usually like this: a few seconds during one programme, silence
            # across the rest of a long capture.  Dropping it costs the viewer
            # nothing, and saying "a track could not be carried over" would
            # imply a loss that did not happen.
            notes.append((
                counted(dropped, *_NOTE_AUDIO_SILENT),
                "The recording has %s audio track%s - typically audio "
                "description - that carries no audio at all within the scenes "
                "you kept. There was nothing to copy, so it is not in the "
                "output. Nothing was lost, and the main audio is unaffected."
                % ("an" if dropped == 1 else "%d" % dropped, plural),
            ))
        elif dropped <= sbr + phantom:
            # The source declares a track it never usefully transmits (no
            # sample rate, no channels).  Skipping it loses nothing, so say so
            # plainly rather than implying the main audio might be missing.
            notes.append((
                counted(dropped, *_NOTE_AUDIO_EMPTY),
                "The recording declares %s audio track%s that carries no actual "
                "audio (no sample rate or channel count) - broadcasters "
                "sometimes register a track and never transmit on it. Nothing "
                "was lost; the main audio is unaffected."
                % ("an" if dropped == 1 else "%d" % dropped, plural),
            ))
        else:
            # Only claim the main audio may be missing when it actually could
            # be - i.e. when nothing survived.  Losing a secondary track (an
            # audio description, say) while the main audio came through fine is
            # worth reporting, but not in alarming terms.
            kept = n_audio - dropped if n_audio else 0
            if kept > 0:
                full = ("%d audio track%s could not be carried over. The main "
                        "audio is present; the missing track%s likely a "
                        "secondary one such as audio description."
                        % (dropped, plural, " is" if dropped == 1 else "s are"))
            else:
                full = ("%d audio track%s could not be carried over - the output "
                        "may be missing its main audio." % (dropped, plural))
            errors.append((counted(dropped, *_NOTE_AUDIO_MISSING), full))
            logger.warning(full)

    # A recording captured part-way through a GOP opens with frames that
    # refer to pictures broadcast before the capture began.  Nothing can
    # decode them, so a scene that keeps them comes out that much short -
    # 34 frames on a Talking Pictures TV recording, and all the user was
    # told was "output ~1.4s shorter than the edit - see logs" (2026-12-13).
    # Count the kept frames shown before the first keyframe and, when they
    # account for the shortfall, say so in place of the bare figure - even
    # under the tolerance below, which a short opening scene can vanish
    # inside entirely (0-20 of the same recording: 21 frames, all lost,
    # and no note at all).
    lead_in = _kept_frames_before_first_keyframe(frame_index, keep_ranges)
    lead_in_seconds = lead_in / fps if fps else 0.0
    if (lead_in and drift < 0
            and abs(drift + lead_in_seconds) <= tolerance_seconds
            and abs(drift) >= lead_in_seconds / 2):
        logger.info(
            "Output is %.2fs shorter than the edit: %d frame(s) before the "
            "recording's first keyframe cannot be decoded.",
            abs(drift), lead_in)
        notes.append((
            NoteText(_NOTE_LEAD_IN, lead_in_seconds),
            "The recording starts part-way through a group of pictures, so "
            "its first %d frame%s (%.1fs) come before the first keyframe and "
            "depend on pictures broadcast before the recording began. No "
            "player or editor can decode them, so they are not in the output. "
            "Nothing else is missing: the rest is %.1fs, as the edit asked."
            % (lead_in, "" if lead_in == 1 else "s", lead_in_seconds,
               actual_seconds),
        ))
    elif abs(drift) > tolerance_seconds:
        direction = "shorter" if drift < 0 else "longer"
        lead_note = (
            " %d frame%s (%.1fs) of that come before the recording's first "
            "keyframe and cannot be decoded by anything."
            % (lead_in, "" if lead_in == 1 else "s", lead_in_seconds)
            if lead_in and drift < 0 else "")
        notes.append((
            NoteText(_NOTE_SHORTER if drift < 0 else _NOTE_LONGER, abs(drift)),
            "Output is ~%.1fs %s than the edit asked for (%.1fs against "
            "%.1fs).%s A fraction of a second is normal for smart cutting, "
            "where the partial GOPs at the cut points are re-encoded; more "
            "than that is worth checking before deleting the source."
            % (abs(drift), direction, actual_seconds, expected_seconds,
               lead_note),
        ))

    if audio_written > 0 and audio_frames == 0:
        full = ("Output has NO audio despite passing through %d track(s); the "
                "source audio codec likely cannot be stream-copied."
                % audio_written)
        errors.append((NoteText(_NOTE_NO_AUDIO), full))
        logger.warning(full)

    if audio_repackaged:
        notes.append((
            NoteText(_NOTE_REPACKAGED),
            "Audio repackaged for the MKV: some broadcasts carry the AAC "
            "channel configuration in-band (LATM) and it isn't constant, which "
            "a single fixed Matroska header can't represent. Snipwright keeps "
            "the frames untouched wherever it can, and checks the result plays; "
            "if it doesn't, the audio is re-encoded to AAC so the file is "
            "watchable rather than lossless-but-silent. The log says which "
            "happened. Setting Audio to Re-encode AAC in the profile skips the "
            "attempt and goes straight to the portable result.",
        ))

    # One line for every source: the length actually written against the
    # length the edit asked for.  The old field-coded branch reported neither,
    # so a truncated export of an HD recording looked exactly like a good one.
    logger.info(
        "Export done: %.2fs written, %.2fs expected (%+.2fs), "
        "%d displayable frames, %d coded pictures%s, "
        "audio dropped=%d/%d, elapsed=%.1fs",
        actual_seconds, expected_seconds, drift,
        expected, produced,
        ", field-coded source" if collapsed else "",
        dropped, n_audio, elapsed,
    )

    #
    # Stats for the completion dialog.
    #

    if frames_lost:
        where = ", ".join("%d:%04.1f" % divmod(t, 60)
                          for t in lost_at[:12] if t is not None)
        where = where or "the joins"
        full = (
            "%d frame%s the edit keeps %s missing from the output or will not "
            "play, although the recording itself plays %s. Look at %s in the "
            "saved file%s before deleting the recording."
            % (frames_lost, "" if frames_lost == 1 else "s",
               "is" if frames_lost == 1 else "are",
               "it" if frames_lost == 1 else "them", where,
               " (and %d more places)" % (len(lost_at) - 12)
               if len(lost_at) > 12 else ""))
        errors.append((counted(frames_lost, *_NOTE_FRAMES_LOST), full))
        logger.warning(full)

    if aspect_stamp is not None and (not aspect_stamp.usable
                                     or aspect_stamp.missed):
        # Said where it is seen: until 2.20.11 a shape that could not be set
        # was only in the log, and the file was found to be wrong on the TV.
        logger.warning(
            "Display aspect %s not set throughout: codec %s, %d header(s) "
            "changed, %d not.", aspect, vcodec, aspect_stamp.stamped,
            aspect_stamp.missed)
        errors.append((
            NoteText(_NOTE_ASPECT_FAILED),
            "The profile asked for %s, but Snipwright could not set that in "
            "this recording's video, so all or part of the file keeps the "
            "shape it was broadcast in. Saving to .mkv sets the shape a "
            "different way, and should work." % aspect,
        ))

    if recode_failed:
        # The cut succeeded but the requested re-encode didn't, so the file is
        # in the source codec.  It goes in `errors` rather than the log alone:
        # a silent "Export complete" here means someone files an H.264 recording
        # away believing it's the HEVC they asked for.
        errors.append((
            NoteText(_NOTE_RECODE_FAILED),
            "The cut completed, but the finishing re-encode failed. The "
            "output is the cut recording in its original codec.",
        ))

    total_frames = sum(b - a + 1 for a, b in keep_ranges)

    # Fall back to size/duration if the container didn't report a bitrate.
    duration_secs = total_frames / fps
    if video_bitrate == 0 and duration_secs > 0 and out_size > 0:
        video_bitrate = int(out_size * 8 / duration_secs)

    stats = {
        "out_path": shown_path,
        "errors": [NoteText(_SEE_LOGS, label) for label, _full in errors],
        "notes": [NoteText(_SEE_LOGS, label) for label, _full in notes],
        # The same, with their full explanations, for a caller that reports
        # them in its own summary - the Joiner, whose scene pieces and final
        # profile pass are exports of their own.  It used to throw these away,
        # so an HEVC join whose re-encode failed finished looking perfect.
        "error_details": list(errors),
        "note_details": list(notes),
        "scenes": len(keep_ranges),
        "scene_table": _scene_table(keep_ranges, segment_durations, fps),
        "video_frames": reported_frames,
        "audio_frames": audio_frames,
        "duration_secs": duration_secs,
        "out_size": out_size,
        "processing_secs": elapsed,
        "fps": (reported_frames / elapsed) if elapsed > 0 else 0.0,
        "audio_tracks": audio_written,
        "dropped_audio": dropped,
        "video_bitrate": video_bitrate,
        "audio_needs_repair": audio_needs_repair,
        "recode_failed": recode_failed,
        # Read off the finished file, like the other figures: what was KEPT.
        "subtitle_tracks": probe_subtitle_tracks(out_path),
    }

    # The completion figures, one per line (like the dialog) so the summary is
    # easy to find in the log later, with any dialog notes/errors echoed below.
    #
    # "Export complete" is right for an export the user asked for, and wrong
    # for the intermediate pieces the joiner renders on its way to one file -
    # a five-scene join logged five completed exports and then a sixth, which
    # reads as six output files rather than one.  Callers doing internal work
    # pass their own label, and `summary_compact` to get one line instead of
    # the twelve-line block: an intermediate piece is only worth reading when
    # something has gone wrong, so it should not look like a finished export.
    if summary_compact:
        logger.info(format_completion_line(
            summary_label or "Export complete:", stats))
    else:
        logger.info("\n".join(format_completion_summary(
            summary_label or "Export complete:", stats,
            notes=notes, errors=errors)))

    return stats


def format_completion_summary(label, stats, notes=(), errors=()):
    """The completion figures as log lines, one per line, like the dialog.

    Shared by the exporter and the joiner so the two cannot drift apart. The
    joiner used to compute its figures for `ExportCompleteDialog` and never
    log them at all, so a join wrote a block per intermediate scene and
    nothing for the finished file - the one number anybody actually wants.

    `stats` is the dict both produce; `notes` and `errors` are (label, full)
    pairs, passed separately because the copies inside `stats` are shortened
    for the dialog and the log has room for the whole thing.
    """
    secs = int(stats.get("duration_secs") or 0)
    lines = [
        label,
        "    Output file     : %s" % stats.get("out_path", ""),
        "    Video length    : %02d:%02d:%02d" % (
            secs // 3600, (secs % 3600) // 60, secs % 60),
        "    Video size      : %.0f MB" % (
            (stats.get("out_size") or 0) / (1024 * 1024)),
        "    Output scenes   : %d" % (stats.get("scenes") or 0),
        "    Video frames    : %d" % (stats.get("video_frames") or 0),
        "    Audio frames    : %d" % (stats.get("audio_frames") or 0),
        "    Audio tracks    : %d" % (stats.get("audio_tracks") or 0),
    ]
    # Subtitles, as the completion window shows them - left out when the
    # finished file could not be read, so "None" is only ever a finding.
    if stats.get("subtitle_tracks") is not None:
        lines.append("    Subtitles       : %s"
                     % describe_subtitle_tracks(stats["subtitle_tracks"]))
    lines += [
        "    Processing time : %.1fs" % (stats.get("processing_secs") or 0.0),
        "    Frames/sec      : %.0f" % (stats.get("fps") or 0.0),
        "    Video bitrate   : %.2f Mbps" % (
            (stats.get("video_bitrate") or 0) / 1_000_000),
    ]
    # The scenes, lined up like the scene list with where each one starts in
    # the saved file.  The joiner's stats carry no table, so it prints none.
    table = stats.get("scene_table")
    if table:
        # A join's rows carry a fifth field: which recording each scene came
        # from, since their start and end are times in different files.
        named = any(len(row) > 4 for row in table)
        lines.append("    Scenes          :   #  Start        End          "
                     "Duration     In saved video"
                     + ("  Recording" if named else ""))
        for i, row in enumerate(table, start=1):
            start, end, dur, at = row[:4]
            line = ("                       %2d  %s  %s  %s  %s"
                    % (i, start, end, dur, at))
            if named:
                line += "   " + (row[4] if len(row) > 4 else "")
            lines.append(line)
    for lbl, full in notes:
        lines.append("    * %s - %s" % (lbl, full))
    for lbl, full in errors:
        lines.append("    ! %s - %s" % (lbl, full))
    return lines


def format_completion_line(label, stats):
    """The same figures on ONE line, for work that is not a finished output.

    The joiner's per-scene pieces are intermediates on the way to a single
    file. Giving each one the full block made a five-scene join look like six
    exports, and buried the one summary that matters under five that do not -
    you only look at a scene at all if something went wrong, and then the
    length and frame count are enough to say which one.
    """
    secs = int(stats.get("duration_secs") or 0)
    return "%s %s (%02d:%02d:%02d, %.0f MB, %d frames, %.1fs)" % (
        label,
        os.path.basename(stats.get("out_path", "") or ""),
        secs // 3600, (secs % 3600) // 60, secs % 60,
        (stats.get("out_size") or 0) / (1024 * 1024),
        stats.get("video_frames") or 0,
        stats.get("processing_secs") or 0.0,
    )


class ExportWorker(QThread):

    # progress emits a dict: percent, phase ('copy'/'encode'/'verify'/'done'),
    # scene, total_scenes
    progress = Signal(dict)
    # finished_ok emits the stats dict from export_ranges
    finished_ok = Signal(dict)
    failed = Signal(str)
    # cancelled emits when the user aborted (so the dialog can close cleanly)
    cancelled = Signal()

    def __init__(self, source_path, out_path, keep_ranges,
                 frame_index, out_format, parent=None,
                 audio_mode="copy", audio_bitrate=0, aspect="source",
                 crop_mode="none", crop=(0, 0, 0, 0), resize=(0, 0),
                 video_mode="copy",
                 encoder_preset="faster", encoder_crf=None,
                 encoder_gop_seconds=None,
                 audio_sync_ms=0, downmix="keep",
                 level_mode="none", level_value=0.0, markers=None):
        super().__init__(parent)
        self.source_path = source_path
        self.out_path = out_path
        self.keep_ranges = keep_ranges
        self.frame_index = frame_index
        self.out_format = out_format
        self.audio_mode = audio_mode
        self.audio_bitrate = audio_bitrate
        self.aspect = aspect
        self.crop_mode = crop_mode
        self.crop = crop
        self.resize = resize
        self.video_mode = video_mode
        self.encoder_preset = encoder_preset
        self.encoder_crf = encoder_crf
        self.encoder_gop_seconds = encoder_gop_seconds
        self.audio_sync_ms = audio_sync_ms
        self.downmix = downmix
        self.level_mode = level_mode
        self.level_value = level_value
        self.markers = markers or []
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            stats = export_ranges(
                self.source_path,
                self.out_path,
                self.keep_ranges,
                self.frame_index,
                out_format=self.out_format,
                audio_mode=self.audio_mode,
                audio_bitrate=self.audio_bitrate,
                aspect=self.aspect,
                crop_mode=self.crop_mode,
                crop=self.crop,
                resize=self.resize,
                video_mode=self.video_mode,
                encoder_preset=self.encoder_preset,
                encoder_crf=self.encoder_crf,
                encoder_gop_seconds=self.encoder_gop_seconds,
                audio_sync_ms=self.audio_sync_ms,
                downmix=self.downmix,
                level_mode=self.level_mode,
                level_value=self.level_value,
                markers=self.markers,
                progress_cb=self.progress.emit,
                cancel_cb=lambda: self._cancel,
            )
        except _Cancelled:
            self.cancelled.emit()
            return
        except Exception as exc:
            # A cancel can surface as a generic error from a killed subprocess;
            # treat anything that arrives after an abort as a cancellation.
            if self._cancel:
                self.cancelled.emit()
            else:
                if not isinstance(exc, ExportError):
                    # Not a failure the exporter explains itself but a fault
                    # in Snipwright - the one-line message alone left a bug
                    # report with nothing to go on.
                    logger.exception("Export raised an unexpected error")
                self.failed.emit(str(exc))
            return
        if self._cancel:
            self.cancelled.emit()
        else:
            self.finished_ok.emit(stats)
