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
from smartcut.media_container import MediaContainer
from smartcut.misc_data import (
    AudioExportInfo,
    AudioExportSettings,
)
from export.sub_flags import subtitle_flags
from export.text_subs import CARRIED_CODECS as _CARRIED_TEXT_SUBS


class ExportError(Exception):
    pass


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
            capture_output=True, text=True,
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
            capture_output=True, text=True).stdout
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
            capture_output=True, text=True,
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


def _jump_between(clock_jumps, t0, t1):
    """Total clock jump, in seconds, lying strictly between t0 and t1."""
    return sum(amount for split, amount in clock_jumps if t0 < split < t1)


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

    return [
        (frame_to_time(source, to_native(a)),
         frame_to_time(source, to_native(b), True))
        for a, b in keep_ranges
    ]


def _audio_stream_decodes(source_path, stream_index, max_seconds=20):
    """True if an audio stream yields at least one decoded frame.

    Used only when the container gives no channel count or sample rate,
    which happens on some broadcast audio-description tracks.  Blank
    parameters mean they could not be determined, not that the stream is
    empty - so ask the decoder, which is the only thing that settles it.

    `stream_index` is PyAV's index, the same numbering the cutter uses - see
    _usable_audio_tracks() for why that matters.  Reads a bounded window
    from the start of the stream rather than the whole file: a track that
    carries anything at all produces frames straight away, and a recording
    can be several gigabytes.  A stream that genuinely holds nothing yields
    nothing here and is correctly dropped.
    """
    import av
    from smartcut.open_options import SOURCE_OPEN_OPTIONS
    try:
        with av.open(source_path, options=SOURCE_OPEN_OPTIONS) as container:
            stream = container.streams[stream_index]
            first = None
            for packet in container.demux(stream):
                if packet.pts is not None:
                    t = float(packet.pts * stream.time_base)
                    first = t if first is None else first
                    if t - first > max_seconds:
                        break
                try:
                    for frame in packet.decode():
                        if frame.samples > 0:
                            return True
                except av.error.FFmpegError:
                    continue          # one bad packet does not settle it
    except Exception:
        # Never let this decide against a track: if the check itself cannot be
        # run, keeping the audio is the safe answer.
        return True
    return False


def _usable_audio_tracks(source_path, n_audio):
    """Return a list of audio-track indices that are actually usable.

    Some broadcast recordings carry a malformed secondary audio track (e.g. a
    visual-impaired "descriptions" track) reporting 0 channels / no sample
    rate.  Passing such a track through corrupts the whole export - smartcut
    can silently drop the video while struggling with it.  So each audio
    stream is checked, and one with no channel count or sample rate is kept
    only if it actually decodes.

    **Read with PyAV - the library the cutter uses - and nothing else.**
    This was an ffprobe call with a deep probe (-analyzeduration 30M
    -probesize 60M), and a deep probe can NUMBER the streams differently from
    a normal one and can leave a stream out altogether.  A BBC Three HD
    recording (2026-10-04) has its main audio at stream 1 and a receiver-mix
    audio-description track at stream 3 - "0 channels (visual impaired)
    (descriptions) (dependent)" - as PyAV and a normal ffprobe both see it;
    the deep probe listed ONE audio stream, called it 2 (the video's number
    elsewhere), and the AD track not at all.  So the track was never even
    considered, its decode check never ran, and the export dropped it -
    after 2.3.16 and 2.3.17 had both fixed AD tracks lost a different way.
    The decode check had the same flaw: a stream number from the deep probe,
    used in a normal one.  Judging the tracks with the cutter's own reader
    makes the tracks judged the tracks cut, in the same order and numbering.

    Always keeps at least track 0 (so we never end up with no audio at all,
    even if probing is inconclusive).
    """
    import av
    from smartcut.open_options import SOURCE_OPEN_OPTIONS
    try:
        # Opened EXACTLY as the cutter opens it (smartcut/open_options.py), so
        # the verdicts are about the streams it will cut, numbered as it
        # numbers them, with the parameters it will see.
        with av.open(source_path, options=SOURCE_OPEN_OPTIONS) as container:
            streams = [
                (s.index,
                 int(getattr(s.codec_context, "channels", 0) or 0),
                 int(s.codec_context.sample_rate or 0),
                 s.codec_context.name or "?",
                 s.metadata.get("language", "") or "",
                 bool(s.disposition & (av.stream.Disposition.visual_impaired
                                       | av.stream.Disposition.descriptions)))
                for s in container.streams.audio
            ]

        usable = []
        for audio_idx, (sidx, channels, rate, codec, language, described) \
                in enumerate(streams):
            label = []
            if language:
                label.append(language)
            if described:
                label.append("audio description")
            logger.info(
                "Audio track %d (source stream %s%s): codec=%s, channels=%d, "
                "sample_rate=%d",
                audio_idx, sidx,
                (", " + ", ".join(label)) if label else "",
                codec, channels, rate,
            )
            if channels > 0 and rate > 0:
                usable.append(audio_idx)
            elif _audio_stream_decodes(source_path, sidx):
                # The container said nothing, but the stream decodes, so it
                # carries audio and must be kept.
                #
                # A zero here means "the parameters could not be worked
                # out", which is not the same as "there is no sound" - and
                # treating the two as equivalent silently threw away real
                # audio-description tracks (2.3.16).  Deeper probing was
                # tried first and is not enough: a BBC One recording with a
                # genuine AD track still read as "mp3, 0 channels, 0 Hz" with
                # a 100 MB probe, while decoding its very first packets
                # returned mono 1152-sample frames without difficulty.
                #
                # UK broadcast AD is often a receiver-mix track, carrying only
                # the narration with silence between descriptions.  Sampling
                # such a track at a few points will find silence nearly every
                # time, so neither a probe nor a spot check can be trusted to
                # declare it empty - whether it decodes at all is the honest
                # question.
                logger.info(
                    "Audio track %d (source stream %s%s) has no parameters in "
                    "the container header, but decodes - keeping it.",
                    audio_idx, sidx,
                    (", " + ", ".join(label)) if label else "",
                )
                usable.append(audio_idx)
            else:
                logger.warning(
                    "Audio track %d (source stream %s%s) carries no audio in "
                    "this recording and will be dropped.",
                    audio_idx, sidx,
                    (", " + ", ".join(label)) if label else "",
                )
        if len(streams) != n_audio:
            # The cutter counted differently: keep everything rather than
            # guess which of its tracks these verdicts belong to.
            logger.warning(
                "Audio probe found %d audio track(s) where the cutter has "
                "%d; keeping all of them.", len(streams), n_audio)
            return list(range(n_audio))

    except Exception:
        # If probing fails entirely, fall back to "all tracks".
        logger.exception("Audio probe failed; keeping all %d track(s)", n_audio)
        return list(range(n_audio))

    if not usable:
        # Probing found nothing usable - keep track 0 as a last resort.
        return [0] if n_audio > 0 else []

    return usable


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
            capture_output=True, text=True,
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
            capture_output=True, text=True,
        ).stdout.strip()
        if out.isdigit():
            video_bitrate = int(out)
    except Exception:
        pass

    return audio_frames, video_bitrate


# Stuffing packet: PID 0x1FFF, which every demuxer discards unread.
_TS_NULL_PACKET = bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xff" * 184
_TS_MIN_PACKETS = 100


def _pad_tiny_ts(path):
    """Pad a very small .ts with stuffing packets so tools recognise it.

    A cut of a frame or two of a flat or still picture can be under 2 KB -
    nine transport packets.  That is too few for the format to be told
    apart: ffprobe guessed "mpeg" and found no video, so a good export was
    refused as "no readable video", and mkvmerge and ffmpeg refused it as
    an unknown file when converting to .mkv or .mp4 (2026-12-13, found
    with a two-frame cut of a synthetic test file; a frame of real
    broadcast HD is tens of kilobytes and never this small).  Null packets
    carry nothing and every player and tool skips them; 100 packets
    (18.8 KB) is comfortably past what mkvmerge needs (it took 49).
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size == 0 or size % 188 or size >= _TS_MIN_PACKETS * 188:
        return
    with open(path, "ab") as f:
        f.write(_TS_NULL_PACKET * (_TS_MIN_PACKETS - size // 188))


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
        out = subprocess.run(cmd, capture_output=True, text=True).stdout.strip()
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


class _Cancelled(Exception):
    """Raised when the user aborts an export, so the run unwinds promptly and
    the caller can clean up partial files instead of finishing the job."""


# Callers outside this module need to tell an abort apart from a failure - the
# batch runner logged a cancelled job as a crash, complete with traceback,
# because all it could catch was Exception.  Same class, public name.
ExportCancelled = _Cancelled


def _run_cancellable(cmd, cancel_cb=None):
    """Run a subprocess like ``subprocess.run(..., capture_output=True)`` but
    abortable: while it runs we poll ``cancel_cb`` a few times a second, and if
    it turns true we kill the process and raise ``_Cancelled``.  stderr is
    captured via a temp file so a chatty ffmpeg can't dead-lock on a full pipe.
    With no ``cancel_cb`` it's a plain blocking run."""
    if cancel_cb is None:
        return subprocess.run(cmd, capture_output=True, text=True)
    import tempfile
    with tempfile.TemporaryFile(mode="w+") as errf:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=errf, text=True
        )
        while proc.poll() is None:
            if cancel_cb():
                proc.kill()
                proc.wait()
                raise _Cancelled()
            time.sleep(0.15)
        errf.seek(0)
        err = errf.read()
    return subprocess.CompletedProcess(cmd, proc.returncode, "", err)


def _target_sar(aspect, width, height):
    """Sample (pixel) aspect ratio that yields display aspect ``aspect`` at the
    given coded ``width`` x ``height``, reduced to lowest terms.

    For a target display ratio of n:d, the pixel ratio is SAR = (n*H)/(d*W) -
    e.g. PAL 720x576 wants 16:15 for 4:3 and 64:45 for 16:9.  Returns
    ``(num, den)`` or ``None`` when the aspect isn't one we stamp or the
    dimensions are unknown.
    """
    dar = {"4:3": (4, 3), "16:9": (16, 9)}.get(aspect)
    if not dar or not width or not height:
        return None
    sar = Fraction(dar[0] * height, dar[1] * width)
    return sar.numerator, sar.denominator


def _probe_video_stream(path):
    """``(codec_name, width, height)`` of the first video stream, or
    ``(None, 0, 0)`` if it can't be read."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height",
             "-of", "default=noprint_wrappers=1", path],
            capture_output=True, text=True,
        ).stdout
        codec, w, h = None, 0, 0
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("codec_name="):
                codec = (line.split("=", 1)[1] or "") or None
            elif line.startswith("width="):
                w = int(line.split("=", 1)[1] or 0)
            elif line.startswith("height="):
                h = int(line.split("=", 1)[1] or 0)
        return codec, w, h
    except Exception:
        return None, 0, 0


def _aspect_correct_source(source_path, aspect, cancel_cb=None, work_dir=None):
    """Stamp a display aspect (4:3 / 16:9) onto a COPY of the source, for
    .ts/.mp4 output, returning the path to that temporary corrected source (or
    None to leave the source untouched).

    Why the source and not the finished cut: smartcut's output carries many SPS
    - one at every copy/re-encode seam - and the H.264 bitstream filter can't
    reassemble that, so stamping the cut truncates the file at the first seam.
    The source has a single, consistent SPS, so the filter handles it cleanly;
    the cut then inherits the corrected aspect on both its copied and its
    re-encoded frames.  (.mkv doesn't come through here at all - it sets the
    aspect on the container at mux time.)

      * H.264 / HEVC: a sample (pixel) aspect ratio in the SPS/VUI, chosen so
        width*SAR : height gives the wanted display ratio (h264_metadata /
        hevc_metadata sample_aspect_ratio);
      * MPEG-2: the display ratio in the sequence header (mpeg2_metadata
        display_aspect_ratio).

    The coded pixels are untouched.  Returns None - leaving the source as-is and
    skipping the override - for "source", an unsupported codec, an ffmpeg
    failure, or (critically) if the rewrite dropped frames, so a fragile stream
    can never yield a short/truncated export.
    """
    if aspect in (None, "", "source"):
        return None

    codec, width, height = _probe_video_stream(source_path)
    codec = (codec or "").lower()

    if codec in ("h264", "hevc"):
        sar = _target_sar(aspect, width, height)
        if sar is None:
            return None
        bsf = "%s_metadata=sample_aspect_ratio=%d/%d" % (codec, sar[0], sar[1])
    elif codec in ("mpeg2video", "mpeg2"):
        dar = {"4:3": "4/3", "16:9": "16/9"}.get(aspect)
        if dar is None:
            return None
        bsf = "mpeg2_metadata=display_aspect_ratio=%s" % dar
    else:
        logger.info(
            "Display-aspect override skipped: codec %r isn't one we can stamp "
            "losslessly.", codec,
        )
        return None

    before = _count_output_frames(source_path)
    # Beside the recording, or in the save's own working folder when the
    # Working folder is in use: it is a copy of the WHOLE recording.
    tmp = source_path + ".aspect-src.ts"
    if work_dir:
        tmp = os.path.join(work_dir,
                           os.path.basename(source_path) + ".aspect-src.ts")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", source_path, "-map", "0", "-c", "copy",
        "-bsf:v", bsf,
        # Keep the stream zero-based, as Quick Stream Fix and the cut stages do.
        "-muxpreload", "0", "-muxdelay", "0",
        "-f", "mpegts", tmp,
    ]
    logger.info("Stamping %s display aspect onto the source via %s.", aspect, bsf)
    proc = _run_cancellable(cmd, cancel_cb=cancel_cb)
    if (proc.returncode != 0 or not os.path.exists(tmp)
            or os.path.getsize(tmp) == 0):
        logger.warning(
            "Source aspect rewrite failed (ffmpeg rc=%s); exporting at the "
            "source aspect.\n%s", proc.returncode,
            (proc.stderr or "").strip()[:500],
        )
        _safe_remove(tmp)
        return None

    after = _count_output_frames(tmp)
    if before and after and after < before - 1:
        # The bitstream filter dropped frames - never proceed, or the cut would
        # come out short.  Leave the source untouched and skip the override.
        logger.warning(
            "Source aspect rewrite dropped frames (%s -> %s); exporting at the "
            "source aspect instead of risking a short file.", before, after,
        )
        _safe_remove(tmp)
        return None
    return tmp


def _safe_remove(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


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


def _video_settings(source_interlaced):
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
                         source_interlaced=source_interlaced)


def _run_smartcut(source_path, out_path, segments, n_audio, keep_ranges, fps,
                  progress_cb=None, cancel_cb=None, source_interlaced=None,
                  media_container=None, drop_reason=None):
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
                        video_settings=_video_settings(source_interlaced),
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
                    video_settings=_video_settings(source_interlaced),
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


# Broadcast audio description tracks are sparse - they carry nothing during
# continuity, advert breaks or silent passages.  A cut that starts in one of
# those gaps has no AD packet for the first several seconds, and a default
# probe gives up before reaching one: the track then reads as "0 channels,
# 0 Hz" and any mux that maps it fails with "sample rate not set".
#
# _usable_audio_tracks already probes the SOURCE deeply for exactly this
# reason (a Film4 mono AD track).  The commands that read the CUT never got
# the same treatment, which is why a scene starting a second before an advert
# break could fail the whole export.  The window is wider here than for the
# source because a cut can begin anywhere in a programme.
DEEP_PROBE = ["-analyzeduration", "120M", "-probesize", "200M"]

# For any ffmpeg step that RE-ENCODES audio: follow the timestamps and fill a
# gap with silence, rather than butt the next samples up against the last.
# An encoder works sample after sample, so a sparse track - UK broadcast
# audio description is often sent only while the narrator speaks - came out
# with every gap removed: a 5USA recording's narration finished 119 s into a
# 249 s MP4 (2026-10-04).  A continuous track has no gaps, so nothing changes.
FILL_AUDIO_GAPS = ["-af", "aresample=async=1"]

# mkvmerge has the same blind spot with its own limit: by default it probes
# 0.3% of a file to find tracks, so a sparse audio description track whose
# first packet is half a minute in simply is not seen, and the .mkv comes out
# missing an audio track with no warning from either tool.
MKVMERGE_PROBE = ["--probe-range-percentage", "100"]

# Surgical per-run audio repair.  Substitutes payloads while preserving every
# timestamp; see export/audio_substitute.py and the call site in
# export_ranges().
AUDIO_REPAIR_ENABLED = True


def _mkvmerge_exe():
    """Resolve the mkvmerge executable.

    Prefer the path the user set in Settings; if that's blank or missing, fall
    back to whatever is found on PATH.  Returns None if neither is available, in
    which case the MKV export uses the ffmpeg fallback.
    """
    try:
        from config.loader import ensure_config
        configured = (
            ensure_config().get("paths", {}).get("mkvmerge_binary", "") or ""
        ).strip()
    except Exception:
        configured = ""
    if configured:
        if os.path.isfile(configured) and os.access(configured, os.X_OK):
            return configured
        logger.warning(
            "Configured mkvmerge path '%s' is missing or not executable; "
            "falling back to PATH.", configured,
        )
    return shutil.which("mkvmerge")


def _have_mkvmerge():
    """True if an mkvmerge executable is available (configured or on PATH)."""
    return _mkvmerge_exe() is not None


def _mkvpropedit_exe():
    """mkvpropedit, from beside the mkvmerge in use or else on PATH."""
    exe = _mkvmerge_exe()
    if exe:
        name = "mkvpropedit" + (".exe" if exe.lower().endswith(".exe") else "")
        beside = os.path.join(os.path.dirname(exe), name)
        if os.path.isfile(beside):
            return beside
    return shutil.which("mkvpropedit")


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
            capture_output=True, text=True, timeout=60,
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
                    "<Simple><Name>TITLE</Name><String>%s</String></Simple>"
                    "<Simple><Name>DESCRIPTION</Name><String>%s</String>"
                    "</Simple></Tag></Tags>\n"
                    % (escape(details["title"]),
                       escape(details["description"])))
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



def _aspect_dar(aspect):
    """The display ratio string mkvmerge/ffmpeg want for an aspect override, or
    None for 'source'/unknown."""
    return {"4:3": "4/3", "16:9": "16/9"}.get(aspect)


# Broadcast audio dispositions worth mirroring onto the output.  Kept small and
# explicit: these are the flags a UK broadcast actually sets that a player uses
# to label or choose a track.  "visual_impaired" (audio description) is the one
# users notice; the others are carried through for faithfulness.
_AUDIO_DISPOSITIONS = ("visual_impaired", "descriptions", "hearing_impaired",
                       "comment", "dub", "original")


def _source_audio_meta(path, sources=None):
    """Per audio track (in stream order): the language and dispositions the
    source carries, so the export can reproduce them faithfully.

    Broadcast .ts flags audio description with an MPEG-TS descriptor that
    ffmpeg surfaces as the visual_impaired/descriptions dispositions; players
    label the track "visual impaired [eng]" from it.  The lossless cut and the
    audio graft both drop these, and none of the output containers translate
    the descriptor across on their own - so the mux step reads them from the
    original recording here and re-states them (see _apply_audio_meta_args).

    Returns a list of dicts: {"language": str, "dispositions": set[str]}.
    Deliberately does NOT invent track names: mirroring the source means a
    track the broadcaster left unnamed stays unnamed, and players fall back to
    language + disposition for their label, exactly as they do on the source.
    """
    entries = ",".join(_AUDIO_DISPOSITIONS)
    tracks = []
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries",
             "stream=index:stream_tags=language:stream_disposition=" + entries,
             "-of", "json", path],
            capture_output=True, text=True,
        ).stdout
        seen = set()
        for s in json.loads(out).get("streams", []):
            idx = s.get("index")
            if idx in seen:      # .ts lists streams once per program
                continue
            seen.add(idx)
            disp = s.get("disposition", {}) or {}
            tracks.append({
                "language": (s.get("tags", {}) or {}).get("language", ""),
                "dispositions": {name for name in _AUDIO_DISPOSITIONS
                                 if disp.get(name)},
            })
    except Exception:
        logger.exception("Source audio metadata probe failed")
    if sources is not None:
        # The output's tracks in order, as positions among the SOURCE's audio
        # tracks.  Matching by position alone put a flag on the wrong track
        # whenever one ahead of it had been left out - an empty or
        # unwritable track, or the retry with the main audio only - and
        # could mark the main audio as audio description (code scan,
        # 2026-11-13).
        blank = {"language": "", "dispositions": set()}
        tracks = [tracks[i] if 0 <= i < len(tracks) else blank
                  for i in sources]
    return tracks


def _ffmpeg_audio_meta_args(ad_source, skip=(), sources=None):
    """ffmpeg args that reproduce the source's per-track audio language and
    dispositions on the output (for the .ts re-interleave, the ffmpeg MKV
    fallback and the MP4 transcode).

    Faithful to the source and nothing more: it sets each track's dispositions
    to exactly the source's set (so nothing spurious is invented and no name is
    added), and restores the language where the intermediate lost it.  Players
    then label an audio-description track from its visual_impaired flag just as
    they do on the original, which keeps the *other* tracks showing their
    language rather than a bare index.
    """
    args = []
    # `skip` lists source tracks that are not in the output.  Metadata is
    # applied by output position, so those have to be left out and the
    # remaining ones renumbered - otherwise every flag lands on the wrong track.
    out_pos = 0
    for i, info in enumerate(_source_audio_meta(ad_source or "",
                                                  sources=sources)):
        if i in skip:
            continue
        # ffmpeg joins multiple disposition flags with "+"; an empty set is
        # cleared with "0" so nothing the muxer added by default lingers.
        disp = "+".join(sorted(info["dispositions"])) if info["dispositions"] \
            else "0"
        args += ["-disposition:a:%d" % out_pos, disp]
        if info["language"]:
            args += ["-metadata:s:a:%d" % out_pos,
                     "language=%s" % info["language"]]
        out_pos += 1
    return args


def _mkvmerge_video_track_id(exe, ts_path):
    """The first video track's id as mkvmerge sees it (needed to target
    --aspect-ratio).  Falls back to 0 - the usual id for a single-video .ts -
    on any failure."""
    try:
        out = run_quick(
            [exe, *MKVMERGE_PROBE, "-J", ts_path], capture_output=True, text=True,
        ).stdout
        data = json.loads(out)
        for t in data.get("tracks", []):
            if t.get("type") == "video":
                return t.get("id", 0)
    except Exception:
        pass
    return 0


# Audio mkvmerge cannot read from an MPEG-TS - it identifies the .ts
# without the track and leaves it out of the .mkv without an error.  Opus
# (YouTube's audio) is the one met so far (2026-10-17).  Named rather than
# found by comparing track counts: mkvmerge also under-reports broadcast
# audio-description tracks whose header has not been parsed yet (most of
# the corpus's raw recordings), and those it does carry through a cut.
MKVMERGE_TS_UNREADABLE = ("opus",)


def _mkvmerge_sees_video(exe, ts_path):
    """False only when mkvmerge reads the cut and finds no video track in it.

    Any failure to ask counts as True, so a probe that cannot run never
    changes which tool builds the .mkv.
    """
    try:
        out = run_quick(
            [exe, *MKVMERGE_PROBE, "-J", ts_path], capture_output=True, text=True,
        ).stdout
        tracks = json.loads(out).get("tracks", [])
    except Exception:
        return True
    return any(t.get("type") == "video" for t in tracks)


def _mkvmerge_missing_audio(exe, ts_path):
    """Codec names of the cut's audio tracks mkvmerge would not read."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_name", "-of", "csv=p=0", ts_path],
            capture_output=True, text=True, timeout=60).stdout
    except Exception:
        return []
    probed = [l.strip().lower() for l in out.splitlines() if l.strip()]
    return sorted({p for p in probed if p in MKVMERGE_TS_UNREADABLE})


def _is_matroska(path):
    """True for a Matroska file, judged by its name as the cut writes it."""
    return str(path).lower().endswith((".mkv", ".mka", ".mks", ".webm"))


def _mkvmerge_subtitle_track_ids(exe, path):
    """Every subtitle track's id as mkvmerge sees it, or [] on any failure."""
    try:
        data = json.loads(run_quick(
            [exe, *MKVMERGE_PROBE, "-J", path], capture_output=True, text=True,
        ).stdout)
        return [t.get("id") for t in data.get("tracks", [])
                if t.get("type") == "subtitles" and t.get("id") is not None]
    except Exception:
        return []


def _relax_ts_audio_via_mkvmerge(ts_path, exe, cancel_cb=None):
    """Repackage a .ts whose copied audio players can't read - losslessly, and
    without disturbing the video.

    smartcut's straight copy of some broadcast LATM (notably 6-channel) yields a
    .ts whose audio ffmpeg and media players can't see at all, even though the
    bytes are valid (mkvmerge reads them fine).  So we let mkvmerge rewrite that
    LATM as native AAC into a temporary .mkv, then ffmpeg muxes a new .ts that
    keeps the ORIGINAL video stream untouched (a straight TS-to-TS copy - the
    video never goes through Matroska, which would upset the field-coded frame
    timing and make playback stutter) and takes the now-readable audio from the
    .mkv.  Nothing is decoded or re-encoded, so the audio samples stay
    bit-identical, the video frames and their timing are exactly as smartcut
    wrote them, and A/V sync is preserved.

    Replaces ts_path in place on success.  Returns True if it worked.
    """
    tmp_mkv = ts_path + ".relax.mkv"
    tmp_ts = ts_path + ".relax.ts"
    try:
        r1 = _run_cancellable([exe, *MKVMERGE_PROBE, "-o", tmp_mkv, ts_path],
                              cancel_cb=cancel_cb)
        if r1.returncode >= 2 or not os.path.exists(tmp_mkv):
            logger.warning(
                "mkvmerge could not repackage the .ts audio: %s",
                (r1.stderr or r1.stdout or "").strip(),
            )
            return False
        # Original video (and any subtitles) from the .ts, readable audio from
        # the .mkv.  The original unreadable audio is simply not mapped.
        r2 = _run_cancellable(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", ts_path, "-i", tmp_mkv,
             "-map", "0:v", "-map", "1:a", "-map", "0:s?",
             "-c", "copy", "-f", "mpegts", tmp_ts],
            cancel_cb=cancel_cb,
        )
        if r2.returncode != 0 or not os.path.exists(tmp_ts):
            logger.warning(
                "ffmpeg could not graft the repackaged audio onto the .ts: %s",
                (r2.stderr or "").strip(),
            )
            return False
        os.replace(tmp_ts, ts_path)
        return True
    finally:
        for p in (tmp_mkv, tmp_ts):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass


def _audio_decode_errors(path, cancel_cb=None, progress_cb=None,
                         span=(0.0, 1.0), phase="verify"):
    """How many decoder complaints the audio produces, across the WHOLE file.

    Returns None if the check itself could not be run, which callers treat as
    "no evidence of a problem" rather than as a failure.

    This used to sample six thirty-second windows rather than decode the lot,
    on the stated grounds that a full decode "costs minutes".  Measured, it
    does not: ten minutes of 5.1 AAC decodes in 1.2 seconds, so a
    three-hour recording costs about twenty - against roughly half a second
    for the windows.  Twenty seconds on an export that already takes minutes
    is worth paying, because sampling cannot do the job being asked of it.
    The fault this check exists to catch is scattered frames - 83 of 415,696
    on the recording that prompted it, sitting at scene starts - and six
    windows covering three minutes of three hours will nearly always miss
    them.  A check that can pass a bad file is worse than the seconds it saves.

    Progress is read from ffmpeg's own -progress output, so the bar moves
    through the decode rather than stepping once per window.

    All audio tracks are decoded, in one pass.  Checking only the first left
    audio description tracks unverified, which is backwards: they are sparse
    by design and so the likeliest to be damaged without anyone noticing.
    """
    total_seconds = _container_seconds(path) or 0.0
    low, high = span

    def report(fraction):
        if progress_cb is None:
            return
        fraction = min(1.0, max(0.0, fraction))
        progress_cb({
            "percent": max(1, min(99,
                                  int(round((low + fraction * (high - low))
                                            * 100)))),
            "phase": phase,
            "scene": 1,
            "total_scenes": 1,
        })

    report(0.0)

    # EVERY audio track, not just the first.  ffmpeg decodes them in one pass,
    # so the second track is nearly free - and an audio description track,
    # silent for long stretches by design, is the one most likely to fail
    # quietly.  It is never track 0.
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error",
        "-i", path, "-map", "0:a?",
        "-progress", "pipe:1", "-f", "null", "-",
    ]
    try:
        proc, err_file = popen_progress(cmd)
    except Exception:
        return None

    try:
        for line in proc.stdout:
            if cancel_cb is not None and cancel_cb():
                proc.kill()
                proc.wait()
                raise _Cancelled()
            line = line.strip()
            if line.startswith("out_time_ms=") and total_seconds:
                try:
                    secs = int(line.split("=", 1)[1]) / 1_000_000.0
                    report(secs / total_seconds)
                except (ValueError, ZeroDivisionError):
                    pass
    finally:
        proc.wait()

    err = read_stderr(err_file) or ""
    report(1.0)
    return sum(
        1 for line in err.splitlines()
        if "not allocated" in line
        or "Invalid data found" in line
        or "Error submitting packet" in line
    )


def _audio_census_ok(candidate, reference, cancel_cb=None,
                     require_tracks=False):
    """True if the finished file holds the audio the cut it came from held.

    A decode check answers "does what is there play?".  It cannot answer "is
    it all there?", because a track missing most of its frames decodes
    perfectly - which is how a two-and-a-half-hour film once shipped with 126
    audio frames in it and passed verification.

    Compares EVERY track, not just the first.  An audio description track is
    silent for long stretches by its nature, so it is the one most likely to
    lose its content quietly, and it is never track 0.

    The tolerance is deliberately loose.  A repackage is not obliged to
    preserve the packet count exactly - a muxer may legitimately drop a
    damaged frame or two - and this is a floor against a track that is
    essentially empty, not an assertion that nothing changed.
    """
    reference_counts = _audio_frame_counts(reference)
    candidate_counts = _audio_frame_counts(candidate)
    # `require_tracks`: every track with audio in it must still be there.
    # For the .mkv, built from a .ts that already holds exactly the tracks
    # wanted, a missing track is a fault, not a choice.  mkvmerge does not
    # read Opus from MPEG-TS at all and leaves it out without an error, so a
    # YouTube download's only audio track vanished from the .mkv and this
    # check passed it - with no audio tracks left there was "nothing to
    # compare" (2026-10-17).
    if require_tracks:
        wanted = len([n for n in (reference_counts or []) if n > 0])
        have = len([n for n in (candidate_counts or []) if n > 0])
        if have < wanted:
            logger.warning(
                "Audio census: %d audio track(s) in the finished file against "
                "%d in the cut it was built from - a track was left out.",
                have, wanted)
            return False
    if not reference_counts or not candidate_counts:
        return True               # nothing to compare; not evidence of a fault

    pairs = list(zip(candidate_counts, reference_counts))

    if len(candidate_counts) != len(reference_counts):
        # An export may legitimately leave a track out - MP4 drops audio that
        # carries nothing in the kept scenes, because an empty track stalls
        # the encode.  Dropping the empty ones from the reference usually
        # lines the two lists back up.
        trimmed = [c for c in reference_counts if c > 0]
        if len(trimmed) == len(candidate_counts):
            pairs = list(zip(candidate_counts, trimmed))
        else:
            # Still not matched, so which track is which is guesswork.  Check
            # the largest on each side - that is the programme audio, which is
            # always present - and say plainly that the rest went unchecked.
            logger.info(
                "Audio census: %d track(s) out against %d in, which cannot be "
                "matched up; checking the main track only.",
                len(candidate_counts), len(reference_counts),
            )
            pairs = [(max(candidate_counts), max(reference_counts))]

    for position, (got, expected) in enumerate(pairs):
        if expected and got < expected * 0.9:
            logger.error(
                "Audio track %d holds %s frame(s) where the cut has %s - the "
                "track is essentially empty, so the file is not being "
                "accepted.", position, got, expected,
            )
            return False

    logger.debug("Audio census: %s frame(s) out, %s in.",
                 candidate_counts, reference_counts)
    return True


def _mkv_audio_ok(mkv_path, cancel_cb=None, reference_path=None,
                  progress_cb=None):
    """True if the repackage into .mkv did not damage the audio.

    mkvmerge repackages broadcast LATM-muxed AAC into Matroska's native A_AAC
    using a single fixed codec configuration.  When the channel configuration
    the output declares does not match the frames, the decoder rejects every
    such frame ("channel element ... is not allocated / Invalid data found")
    and the .mkv is silent even though mkvmerge reported success.

    The question is whether the REPACKAGE broke the audio, not whether the
    audio is flawless - and those are different questions on a broadcast
    recording.  A recording with a little digital breakup carries a handful of
    frames no decoder can read: 53 of 500,483 on the Channel 4 file this was
    written against.  Failing on any complaint at all meant two damaged
    frames, present in the source and in every intermediate, condemned a
    perfectly good repackage - so the export rebuilt with ffmpeg, saw the same
    two frames, and re-encoded the whole track.  An hour of work and a real
    loss of quality, to fix nothing.

    So compare against the intermediate the .mkv was built from.  No more
    errors than the source already had means the repackage introduced none,
    whatever the absolute count.  Without a reference, only a clean decode
    counts - the old behaviour.
    """
    # The check gets the WHOLE bar, and the reference pass - when it runs -
    # starts a fresh one under its own phase.
    #
    # It used to be half the bar each, reserving the top half for a reference
    # pass that only runs when the first pass finds complaints, which is the
    # minority of exports. On the common clean file the bar therefore filled
    # to 50%, `done()` jumped it to 99, and the user saw it leap from half to
    # full with nothing in between - reported as "gets to 50% and then jumps
    # straight to 100%". The check really had finished at 50%; the bar was
    # simply describing work that was not going to happen.
    #
    # Reserving space for the rare branch made the common case wrong. Better
    # to let the common case run edge to edge and treat the rare second pass
    # as what it is - a second pass, with its own label and its own bar.
    # `verify_reference` is a distinct phase precisely so a consumer can tell
    # them apart and restart rather than clamp; consumers that weight phases
    # fall back to a default for names they do not know.
    def done():
        if progress_cb is not None:
            progress_cb({"percent": 99, "phase": "verify",
                         "scene": 1, "total_scenes": 1})

    got = _audio_decode_errors(mkv_path, cancel_cb=cancel_cb,
                               progress_cb=progress_cb, span=(0.0, 1.0))
    if got is None:
        done()
        return True            # never block an export on a verification hiccup
    if got == 0:
        done()
        return True
    if reference_path is None or not os.path.exists(reference_path):
        done()
        return False
    baseline = _audio_decode_errors(reference_path, cancel_cb=cancel_cb,
                                    progress_cb=progress_cb, span=(0.0, 1.0),
                                    phase="verify_reference")
    if baseline is None:
        done()
        return False
    if got <= baseline:
        logger.info(
            "MKV audio shows %d decoder complaint(s), the same as the cut it "
            "was built from - these are damaged frames in the recording, not "
            "the repackage. Keeping the lossless audio.",
            got,
        )
        return True
    return False


def _chapter_marks(segment_durations, extra_marks=None):
    """Chapter start times for the output, in seconds, plus its total length.

    A chapter starts at every scene join, as it always has.  `extra_marks` are
    the user's own chapter marks (the A key), already converted to output time
    by `_marks_in_output`.  Both end up in one sorted list.

    Marks that coincide with a scene join are dropped rather than written
    twice: a mark placed on a cut point is the same chapter either way, and
    two chapters a millisecond apart is a mess to navigate.
    """
    starts = []
    cursor = 0.0

    for dur in segment_durations:
        starts.append(cursor)
        cursor += float(dur)

    total = cursor

    for mark in (extra_marks or []):
        mark = float(mark)
        if 0.0 <= mark < total:
            starts.append(mark)

    starts.sort()

    # About one frame's worth: closer together than this and they are the
    # same point as far as anyone navigating the file is concerned.
    tolerance = 0.05

    merged = []
    for start in starts:
        if merged and start - merged[-1] < tolerance:
            continue
        merged.append(start)

    return merged, total


def _write_ffmetadata_chapters(meta_path, segment_durations, extra_marks=None):
    """Write the output's chapters as an ffmpeg metadata file; returns its path.

    The same list mkvmerge is given - a chapter at every scene join plus the
    user's own marks - for the ffmpeg-written .mkv and for an .mp4.
    """
    chapters = [";FFMETADATA1"]
    starts, total = _chapter_marks(segment_durations, extra_marks)

    for i, start in enumerate(starts, start=1):
        start_ms = int(round(start * 1000))

        # Each chapter runs to the next one, the last to the end of the file.
        next_start = starts[i] if i < len(starts) else total
        end_ms = int(round(next_start * 1000))

        # Human-readable timecode of the chapter start (HH:MM:SS).
        total_s = start_ms // 1000
        h, rem = divmod(total_s, 3600)
        m, s = divmod(rem, 60)
        tc = f"{h:02d}:{m:02d}:{s:02d}"

        chapters += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start_ms}",
            f"END={end_ms}",
            f"title=Chapter {i:02d} ({tc})",
        ]

    with open(meta_path, "w") as f:
        f.write("\n".join(chapters) + "\n")
    return meta_path


def _marks_in_output(markers, keep_ranges, frame_index, segment_durations,
                     clock_jumps=()):
    """Convert source-frame chapter marks into output times, in seconds.

    A mark only survives if it falls inside a kept range - one sitting in cut
    material has nowhere to go.  Its position is measured from the start of
    the range it lands in, then offset by the scenes already written, so it
    stays on the same picture it was placed on.

    Times come from the frame index rather than frame arithmetic, for the same
    reason the scene joins do: on field-coded HD the per-frame spacing is not
    a uniform 1/fps, so counting frames drifts.  Any leap in the source clock
    between the range start and the mark (see _source_clock_jumps) is taken
    out, as the cut itself takes it out.
    """
    if not markers:
        return []

    out = []

    for mark in sorted(markers):

        offset = 0.0

        for (start, end), duration in zip(keep_ranges, segment_durations):

            if start <= mark <= end:
                try:
                    mark_s = frame_index.seconds_of(mark)
                    start_s = frame_index.seconds_of(start)
                    into = (
                        mark_s - start_s
                        - _jump_between(clock_jumps, start_s, mark_s)
                    )
                except Exception:
                    break

                out.append(offset + max(0.0, into))
                break

            offset += float(duration)

    return out


def _write_mkv_chapters(ts_path, mkv_path, segment_durations, aspect="source",
                        cancel_cb=None, progress_cb=None, ad_source=None,
                        extra_marks=None, problems=None, audio_sources=None):
    """Build the final .mkv from the cut .ts, one chapter per scene.

    mkvmerge (mkvtoolnix) is preferred: it repackages the broadcast LATM-muxed
    AAC into Matroska's native A_AAC, which is the most portable result.  But it
    does so with a single fixed configuration, and Channel 4 HD's in-band,
    varying channel config can't be captured that way - the repackaged audio
    then won't decode (a silent .mkv).  So we verify the muxed audio and, if it
    doesn't decode, rebuild with ffmpeg, which stream-copies the LATM frames
    untouched (generic A_MS/ACM wrapper) - less "native", but it actually plays
    in Plex/Jellyfin and other ffmpeg-based players.  The video is copied
    untouched either way.  If mkvmerge isn't installed we use ffmpeg directly.

    A 4:3/16:9 `aspect` override is written as the container's display
    dimensions (mkvmerge --aspect-ratio, ffmpeg -aspect) rather than into the
    H.264 bitstream, so field-coded HD keeps the seek points smartcut produced.

    The mux and the audio verify/rebuild have no measurable progress but can take
    20-30s, so we flag each stage to `progress_cb` with a negative percent - a
    cue for the UI to show a busy/pulsing bar instead of a frozen one.

    `problems`, a list, receives a (headline, explanation) pair for each fault
    the finished file still has.  Two used to go only to the log, so the
    summary showed nothing worse than its "repackaged audio" footnote over an
    .mkv whose audio was missing or would not play (code scan, 2026-11-13).
    """
    def _problem(label, full):
        logger.error(full)
        if problems is not None:
            problems.append((NoteText(label), full))

    def _busy(phase):
        if progress_cb is not None:
            progress_cb({"phase": phase, "percent": -1})

    if cancel_cb is not None and cancel_cb():
        raise _Cancelled()
    exe = _mkvmerge_exe()
    if exe and not _is_matroska(ts_path) and not _mkvmerge_sees_video(exe, ts_path):
        # A cut of a single HEVC frame: mkvmerge finds no video track in it
        # at all - it seems to need the start of a second picture to know
        # the first has ended - and wrote an .mkv with no tracks, which
        # nothing could open (2026-12-13).  ffmpeg reads it; let it build
        # the file, as it does when mkvmerge is not installed.
        logger.info("mkvmerge finds no video in the cut; building the .mkv "
                    "with ffmpeg instead.")
        exe = None
    # Only a transport stream: from a Matroska intermediate mkvmerge reads
    # Opus itself, and the route below would add the audio a second time.
    missing = (_mkvmerge_missing_audio(exe, ts_path)
               if exe and not _is_matroska(ts_path) else [])
    if missing:
        # mkvmerge cannot read every audio track from the cut - Opus, from a
        # YouTube download, it does not take from MPEG-TS at all - and would
        # leave those out without an error.  ffmpeg copies them unchanged.
        #
        # So ffmpeg lifts the audio out of the .ts into a Matroska audio
        # file, unchanged, and mkvmerge takes the video from the .ts as
        # usual and the audio from that.  Not ffmpeg for the whole .mkv:
        # the cut of a YouTube MP4 carries video packets with no timestamp
        # at all, which mkvmerge copes with and ffmpeg's Matroska muxer
        # refuses ("Can't write packet with unknown timestamp") - the first
        # version of this fix failed exactly so on the real file.
        logger.info(
            "mkvmerge cannot read %s audio from the cut's .ts; taking the "
            "audio across with ffmpeg, unchanged.", ", ".join(missing))
        _busy("finalise_mkv")
        audio_mka = mkv_path + ".audio.mka"
        try:
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 *DEEP_PROBE, "-i", ts_path, "-map", "0:a", "-c", "copy",
                 audio_mka], capture_output=True, text=True)
            if r.returncode != 0 or not os.path.exists(audio_mka):
                raise ExportError("Taking the audio out of the cut failed:\n"
                                  + (r.stderr or "").strip())
            _write_mkv_chapters_mkvmerge(ts_path, mkv_path, segment_durations,
                                         exe, aspect=aspect,
                                         cancel_cb=cancel_cb,
                                         ad_source=ad_source,
                                         extra_marks=extra_marks,
                                         extra_inputs=[audio_mka],
                                         audio_sources=audio_sources)
        finally:
            if os.path.exists(audio_mka):
                os.remove(audio_mka)
        if not _audio_census_ok(mkv_path, ts_path, cancel_cb=cancel_cb,
                                require_tracks=True):
            _problem(_NOTE_MKV_NO_AUDIO,
                     "The .mkv is missing audio that the cut it was built "
                     "from has - see the audio census in the log. The .ts "
                     "output from the same cut keeps it.")
        return False
    if exe:
        _busy("finalise_mkv")
        _write_mkv_chapters_mkvmerge(ts_path, mkv_path, segment_durations, exe,
                                     aspect=aspect, cancel_cb=cancel_cb,
                                     ad_source=ad_source,
                                     extra_marks=extra_marks,
                                     audio_sources=audio_sources)
        # The verify used to run under the mux's busy indicator, so the
        # decode looked like the mux still going.  It reports its own phase
        # now.  The census runs first: it is far cheaper than the decode, and
        # a file that has lost most of its frames need not be decoded to be
        # rejected.
        if (_audio_census_ok(mkv_path, ts_path, cancel_cb=cancel_cb,
                             require_tracks=True)
                and _mkv_audio_ok(mkv_path, cancel_cb=cancel_cb,
                                  reference_path=ts_path,
                                  progress_cb=progress_cb)):
            # Don't name a codec here.  This used to say "repackaged to native
            # AAC", which is right for the broadcast LATM case this path was
            # written for but wrong for anything else - a Dolby Digital Plus
            # source logged as having been turned into AAC when both the input
            # and the output were E-AC-3 and nothing had been converted at all.
            logger.info(
                "MKV audio repackaged into its native Matroska form by "
                "mkvmerge (verified decodable)."
            )
            return False
        logger.warning(
            "mkvmerge's MKV audio won't decode; rebuilding with ffmpeg to keep "
            "the broadcast audio intact (see the export summary for why)."
        )
        _busy("rebuild_audio")
        _write_mkv_chapters_ffmpeg(ts_path, mkv_path, segment_durations,
                                   aspect=aspect, cancel_cb=cancel_cb,
                                   ad_source=ad_source,
                                   extra_marks=extra_marks,
                                   audio_sources=audio_sources)

        # Verify the rebuild too.  When a broadcast changes its channel
        # configuration part-way through - Channel 4 HD films do - no lossless
        # route can work: Matroska stores one configuration for the track, so
        # whichever is written, the frames using the other one fail to decode
        # ("channel element 1.0 is not allocated").  Both mkvmerge and ffmpeg
        # hit the same wall, and shipping the result means an export that took
        # an hour produces a file that will not play.
        #
        # So re-encode the audio, which normalises the stream to one
        # configuration.  It is a real loss of quality, and it is still far
        # better than a file nobody can watch.
        if (_audio_census_ok(mkv_path, ts_path, cancel_cb=cancel_cb,
                             require_tracks=True)
                and _mkv_audio_ok(mkv_path, cancel_cb=cancel_cb,
                                  reference_path=ts_path,
                                  progress_cb=progress_cb)):
            return True
        logger.warning(
            "The rebuilt MKV audio won't decode either - its configuration "
            "changes part-way through (a broadcast switching channel layout, "
            "or a join of sound from different encoders), which no lossless "
            "route can put into Matroska. Re-encoding the audio to AAC so "
            "the file plays."
        )
        _busy("recode_audio")
        # Rebuild from the .ts rather than re-encoding the .mkv just written:
        # that .mkv's audio header is the thing that is wrong, so decoding it
        # yields almost no samples and the "re-encoded" track comes out
        # seconds long.
        if _reencode_mkv_audio_from_ts(
                ts_path, mkv_path, segment_durations, aspect=aspect,
                cancel_cb=cancel_cb, ad_source=ad_source,
                extra_marks=extra_marks, progress_cb=progress_cb,
                total_seconds=sum(segment_durations or []),
                audio_sources=audio_sources):
            logger.info("MKV audio re-encoded to AAC (verified decodable).")
        else:
            _problem(_NOTE_MKV_AUDIO_UNPLAYABLE,
                     "Couldn't re-encode the MKV audio; the file's audio may "
                     "not play. Export it again with Audio set to AAC in the "
                     "profile, or save it as .ts.")
        return True
    else:
        logger.warning(
            "mkvmerge (mkvtoolnix) not found; using ffmpeg for the MKV.  The "
            "audio is kept as broadcast LATM in the generic A_MS/ACM wrapper - "
            "it plays in Plex/Jellyfin and other ffmpeg-based players.  Install "
            "mkvtoolnix (or set its path in Settings) for native AAC where the "
            "broadcast allows it."
        )
        _busy("rebuild_audio")
        _write_mkv_chapters_ffmpeg(ts_path, mkv_path, segment_durations,
                                   aspect=aspect, cancel_cb=cancel_cb,
                                   ad_source=ad_source,
                                   extra_marks=extra_marks,
                                   audio_sources=audio_sources)
        return True


def _write_mkv_chapters_mkvmerge(ts_path, mkv_path, segment_durations, exe,
                                 aspect="source", cancel_cb=None, ad_source=None,
                                 extra_marks=None, extra_inputs=(),
                                 audio_sources=None):
    """Mux the cut .ts into .mkv with mkvmerge (native AAC, lossless)."""
    # mkvmerge's simple/OGM chapter format: absolute HH:MM:SS.mmm timestamps.
    lines = []
    starts, _total = _chapter_marks(segment_durations, extra_marks)

    for i, start in enumerate(starts, start=1):
        start_ms = int(round(start * 1000))
        total_s = start_ms // 1000
        h, rem = divmod(total_s, 3600)
        m, s = divmod(rem, 60)
        ms = start_ms % 1000
        lines.append("CHAPTER%02d=%02d:%02d:%02d.%03d" % (i, h, m, s, ms))
        lines.append(
            "CHAPTER%02dNAME=Chapter %02d (%02d:%02d:%02d)" % (i, i, h, m, s)
        )

    chapter_path = mkv_path + ".chapters.txt"
    with open(chapter_path, "w") as f:
        f.write("\n".join(lines) + "\n")

    try:
        cmd = [
            exe,
            *MKVMERGE_PROBE,
            "-o", mkv_path,
            "--chapters", chapter_path,
        ]
        dar = _aspect_dar(aspect)
        if dar:
            # Set the display aspect on the container (no bitstream rewrite).
            vid = _mkvmerge_video_track_id(exe, ts_path)
            cmd += ["--aspect-ratio", "%d:%s" % (vid, dar)]
            logger.info("Setting %s display aspect on the MKV (track %d).",
                        aspect, vid)
        # Re-state broadcast audio-description marking.  The .ts carries it as
        # an MPEG-TS descriptor which mkvmerge doesn't translate, so the MKV
        # would show a bare "[eng]" where the .ts shows "visual impaired
        # [eng]".  Read it from the original recording (ad_source) rather than
        # the cut intermediate: smartcut's remux and the lossless audio graft
        # both drop the descriptor, so the intermediate no longer carries it.
        # Matroska's own equivalent is the visual-impaired track flag plus a
        # track name; map the source audio order onto mkvmerge's track ids and
        # set both on any flagged track.
        # Re-state the source's audio-description marking on the MKV.  The .ts
        # carries it as an MPEG-TS descriptor that mkvmerge doesn't translate,
        # and the cut/graft dropped it from the intermediate, so read it from
        # the original recording (ad_source).  We set only Matroska's
        # visual-impaired FLAG - not a track name - so players label the track
        # from the flag exactly as they do on the source, and the other tracks
        # keep showing their language rather than a bare index.
        meta = _source_audio_meta(ad_source or ts_path, sources=audio_sources)
        if any("visual_impaired" in t["dispositions"] for t in meta):
            try:
                ident = json.loads(run_quick(
                    [exe, *MKVMERGE_PROBE, "-J", ts_path], capture_output=True, text=True,
                ).stdout)
                audio_tids = [t.get("id") for t in ident.get("tracks", [])
                              if t.get("type") == "audio"]
            except Exception:
                logger.exception("mkvmerge identify failed; AD flag not set")
                audio_tids = []
            # --visual-impaired-flag needs MKVToolNix 52+ (2021); older ones
            # reject unknown options outright, so probe before using it.
            try:
                have_vi_flag = "--visual-impaired-flag" in run_quick(
                    [exe, "--help"], capture_output=True, text=True,
                ).stdout
            except Exception:
                have_vi_flag = False
            for info, tid in zip(meta, audio_tids):
                if "visual_impaired" not in info["dispositions"] or tid is None:
                    continue
                if have_vi_flag:
                    cmd += ["--visual-impaired-flag", "%d:1" % tid]
                # Nor is audio description a DEFAULT track.  mkvmerge marks
                # every track from a .ts default (see the subtitles below),
                # so the AD track claimed to be a sound a player may choose
                # on its own; most took the first, but nothing said they
                # must.  (User request, 2026-12-11.)
                cmd += ["--default-track", "%d:0" % tid]
                logger.info(
                    "Marking MKV track %d as visual impaired and not default "
                    "(broadcast audio description).", tid,
                )
        # Subtitles must not be a DEFAULT track.  A transport stream carries no
        # default-track information, so mkvmerge marks every track default -
        # subtitles included - and in Matroska that tells a player to show
        # them.  Every broadcast recording exported to .mkv opened with its
        # subtitles on, and the user had to switch them off each time.  This
        # went unnoticed while subtitles were being dropped altogether (fixed
        # in 2.7.25 and 2.7.28).  `--default-track` is the older spelling of
        # `--default-track-flag`, accepted by every MKVToolNix version.
        #
        # Only for a transport-stream input, though.  A Blu-ray or DVD rip is
        # cut to a MATROSKA intermediate, which carries the disc's own flags -
        # and mkvmerge keeps those by itself - so clearing them would switch
        # off a track the rip deliberately marks default (2026-10-14).
        if not _is_matroska(ts_path):
            for tid in _mkvmerge_subtitle_track_ids(exe, ts_path):
                cmd += ["--default-track", "%d:0" % tid]
        cmd.append(ts_path)
        cmd += list(extra_inputs)
        result = _run_cancellable(cmd, cancel_cb=cancel_cb)
        # mkvmerge: 0 = OK, 1 = OK with warnings, 2 = error.
        if result.returncode >= 2 or not os.path.exists(mkv_path):
            raise ExportError(
                "mkvmerge failed:\n%s"
                % ((result.stderr or result.stdout or "").strip())
            )
        if result.returncode == 1:
            logger.info(
                "mkvmerge completed with warnings:\n%s",
                (result.stdout or "").strip(),
            )
    finally:
        if os.path.exists(chapter_path):
            os.remove(chapter_path)


def _dominant_audio_profile(ts_path, stream=0):
    """(channels, bitrate) to re-encode a varying audio track to.

    The fallbacks that collapse a track to one configuration used to be
    hardcoded to `-ac 2`, on the reasoning that stereo is what every player
    handles.  That is true and beside the point: a Channel 4 HD film is 5.1
    for its whole length apart from the continuity announcements at the advert
    breaks - 124 frames of 415,696 on the recording this was measured against -
    and stereo threw the surround mix away for the sake of a few seconds of
    bumper.  The majority configuration is what the programme actually is, so
    that is what the fallback should keep.

    The bitrate is measured from the dominant frames for the same reason:
    192 kbps is a reasonable stereo figure and a poor 5.1 one.

    Falls back to stereo only when nothing can be read at all, because guessing
    a channel count we have not measured is how a stereo source would end up
    upmixed to a silent 5.1.  A bitrate of None means "say nothing to the
    encoder": forcing a figure nobody measured is the fault this replaces, not
    a safe default.
    """
    from export import audio_repair

    channels, measured = audio_repair.source_profile(ts_path, stream)

    if not channels:
        logger.info(
            "Couldn't measure the audio's channel configuration; "
            "re-encoding to stereo."
        )
        return 2, None

    # Only reject a measurement that cannot be right.  A figure outside this
    # range means the sample it was taken from was too small to divide by, not
    # that the broadcaster sent something unusual.
    bitrate = measured if measured and 32000 <= measured <= 1024000 else None

    logger.info(
        "Audio re-encode target: %dch at %s.",
        channels,
        "%d kbps" % (bitrate // 1000) if bitrate
        else "the encoder's own rate - no source bitrate could be read",
    )
    return channels, bitrate


def _audio_frame_counts(path):
    """Packets in EVERY audio track, in order.  [] if they can't be counted.

    Used to catch a "successful" mux or re-encode that produced almost
    nothing: a two-second track decodes without a single complaint, so a
    decode check alone calls it verified.

    Every track, not just the first.  An audio description track is silent for
    long stretches by its nature, which makes it exactly the sort that can
    lose its content without anyone noticing, and it is never track 0.
    """
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "a",
        "-count_packets", "-show_entries", "stream=index,nb_read_packets",
        "-of", "csv=p=0", path,
    ]
    try:
        result = _run_cancellable(cmd)
    except _Cancelled:
        raise
    except Exception:
        return []

    # Keyed by stream index and de-duplicated: ffprobe lists an MPEG-TS stream
    # once per program, so a two-track recording comes back as four rows.
    seen = {}
    for line in (result.stdout or "").splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2:
            continue
        try:
            seen.setdefault(int(parts[0]), int(parts[1]))
        except ValueError:
            continue
    return [seen[k] for k in sorted(seen)]


def _audio_frame_count(path, stream=0):
    """Packets in one audio track, or None if it can't be counted."""
    counts = _audio_frame_counts(path)
    try:
        return counts[stream]
    except IndexError:
        return None


def _reencode_mkv_audio_from_ts(ts_path, mkv_path, segment_durations,
                                aspect="source", cancel_cb=None,
                                ad_source=None, extra_marks=None,
                                progress_cb=None, total_seconds=0.0,
                                audio_sources=None):
    """Rebuild the .mkv from the cut .ts with the audio re-encoded to AAC.

    The last resort for a recording whose channel configuration varies within
    the kept ranges.  Matroska stores one configuration per track, so no
    lossless route exists; a decode-and-re-encode collapses the stream to one.

    The source is the .ts, not the .mkv that was just written, because that
    .mkv's audio header is exactly what is wrong.  Returns True if the result
    both decodes and actually contains audio.
    """
    expected = _audio_frame_count(ts_path)
    try:
        _write_mkv_chapters_ffmpeg(
            ts_path, mkv_path, segment_durations, aspect=aspect,
            cancel_cb=cancel_cb, ad_source=ad_source,
            extra_marks=extra_marks, audio_reencode=True,
            progress_cb=progress_cb, total_seconds=total_seconds,
            audio_sources=audio_sources)
    except _Cancelled:
        raise
    except Exception as exc:
        logger.warning("Audio re-encode couldn't run: %s", exc)
        return False

    got = _audio_frame_count(mkv_path)
    if expected and got is not None and got < expected * 0.9:
        # A near-empty track decodes perfectly, so the decode check cannot
        # catch this on its own.  This is what shipped a 2.5-hour film with
        # 126 audio frames in it and called the result verified.
        logger.error(
            "The re-encoded MKV audio holds %s frame(s) where the cut has "
            "%s - the track is essentially empty, so it is not being "
            "accepted.", got, expected,
        )
        return False
    if not _mkv_audio_ok(mkv_path, cancel_cb=cancel_cb):
        logger.warning("The re-encoded audio still won't decode.")
        return False
    return True


def _write_mkv_chapters_ffmpeg(ts_path, mkv_path, segment_durations,
                               aspect="source", cancel_cb=None, ad_source=None,
                               extra_marks=None, audio_reencode=False,
                               progress_cb=None, phase="recode_audio",
                               total_seconds=0.0, audio_sources=None):
    """Fallback MKV mux via ffmpeg (lossless, but audio stays LATM-in-ACM).

    audio_reencode collapses the audio to plain stereo AAC instead of copying
    it.  That is the last resort for a recording whose channel configuration
    varies within the cut, and it must be done HERE, from the .ts, because the
    .ts holds correct per-frame headers.  Re-encoding the finished .mkv
    instead means decoding a track whose header is already wrong: nearly every
    frame is rejected, the encoder receives almost nothing, and the result is
    a technically-valid audio track a couple of seconds long.
    """
    meta_path = _write_ffmetadata_chapters(
        mkv_path + ".chapters.txt", segment_durations, extra_marks)

    try:
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            *DEEP_PROBE,
            "-i", ts_path,
            "-i", meta_path,
            "-map", "0:v",
            "-map", "0:a?",
            "-map", "0:s?",
            "-map_metadata", "1",
        ]
        if audio_reencode:
            # The MAJORITY configuration, not stereo.  Collapsing to one
            # configuration is the point; collapsing to two channels was an
            # extra loss nobody asked for - see _dominant_audio_profile.
            channels, bitrate = _dominant_audio_profile(ts_path)
            cmd += [
                "-c:v", "copy", "-c:s", "copy",
                "-c:a", "aac", "-ac", str(channels),
            ]
            if bitrate:
                cmd += ["-b:a", "%dk" % (bitrate // 1000)]
        else:
            cmd += ["-c", "copy"]
        # Re-state the source's audio dispositions and language (visual-
        # impaired flag included).  ffmpeg carries the flag through by itself
        # when the intermediate still has it, but the cut/graft can drop it -
        # so we mirror it from the original recording.  No track name is set:
        # the flag alone is what players label from, matching the source.
        cmd += _ffmpeg_audio_meta_args(ad_source or ts_path,
                                       sources=audio_sources)
        dar = _aspect_dar(aspect)
        if dar:
            # Container display aspect, set without re-encoding the video.
            cmd += ["-aspect", dar]
            logger.info("Setting %s display aspect on the MKV (ffmpeg).", aspect)
        # Subtitles are not a default track - see the same step in
        # _write_mkv_chapters_mkvmerge.  ffmpeg marks the first stream of each
        # kind default unless told otherwise.
        # As in the mkvmerge step, a Matroska intermediate already carries
        # the source's own flags, which are restated instead.
        if _is_matroska(ts_path):
            cmd += subtitle_flags(ts_path)
        else:
            cmd += ["-disposition:s", "0"]
        cmd.append(mkv_path)
        if audio_reencode and progress_cb is not None and total_seconds > 0:
            # A whole-film audio re-encode takes minutes.  Report real
            # progress rather than a pulsing bar that says nothing: this is
            # the same -progress plumbing the MP4 path already uses, and the
            # absence of it here is why an MKV re-encode looked indefinitely
            # hung.
            result = _run_ffmpeg_with_progress(
                cmd + ["-progress", "pipe:1"], total_seconds, progress_cb,
                phase, cancel_cb=cancel_cb,
            )
        else:
            result = _run_cancellable(cmd, cancel_cb=cancel_cb)
        if result.returncode != 0:
            raise ExportError(
                f"Adding MKV chapters failed:\n{result.stderr.strip()}"
            )
    finally:
        if os.path.exists(meta_path):
            os.remove(meta_path)


def _audio_codec_names(path):
    """[(stream index, codec name)] for the audio streams in `path`."""
    out = []
    try:
        text = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index,codec_name",
             "-of", "csv=p=0", path],
            capture_output=True, text=True,
        ).stdout
    except OSError:
        return out
    seen = set()
    for line in text.splitlines():
        parts = [x for x in line.split(",") if x]
        if len(parts) >= 2 and parts[0] not in seen:
            seen.add(parts[0])
            out.append((parts[0], parts[1].strip()))
    return out


class _ProcResult:
    """Just enough of subprocess.CompletedProcess for the callers here."""

    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _run_ffmpeg_with_progress(cmd, total_seconds, progress_cb, phase,
                              cancel_cb=None):
    """Run ffmpeg, turning its -progress output into percentages."""
    proc, err_file = popen_progress(cmd)
    try:
        for line in proc.stdout:
            if cancel_cb is not None and cancel_cb():
                proc.kill()
                proc.wait()
                raise _Cancelled()
            line = line.strip()
            if not line.startswith("out_time="):
                continue
            stamp = line.split("=", 1)[1].strip()
            try:
                h, m, sec = stamp.split(":")
                done = int(h) * 3600 + int(m) * 60 + float(sec)
            except ValueError:
                continue
            progress_cb({
                "percent": max(1, min(99, int(done / total_seconds * 100))),
                "phase": phase,
                "scene": 1,
                "total_scenes": 1,
            })
        err = read_stderr(err_file)
    finally:
        proc.wait()
    return _ProcResult(proc.returncode, "", err or "")


def _audio_stream_indexes(path):
    """The container's audio stream indexes, in order."""
    try:
        result = _run_cancellable([
            "ffprobe", "-v", "error", *DEEP_PROBE,
            "-select_streams", "a",
            "-show_entries", "stream=index", "-of", "csv=p=0", path,
        ])
    except Exception:
        return []
    # MPEG-TS carries a stream in more than one program, and ffprobe lists it
    # once per program - so this comes back with every index repeated.  Left
    # as-is that inflates the track count and the caller maps streams which do
    # not exist.  Deduplicate, keeping the order.
    out = []
    for line in (result.stdout or "").splitlines():
        line = line.strip().rstrip(",")
        if line.isdigit() and int(line) not in out:
            out.append(int(line))
    return out


def _repair_audio_configs(ts_path, cancel_cb=None, progress_cb=None):
    """Make every audio track in the cut a single channel configuration.

    Broadcast AAC changes configuration at advert breaks, and a scene boundary
    a fraction of a second the wrong side of one leaves a handful of frames in
    the other configuration.  MP4 and Matroska hold one configuration per
    track, so those few frames make the whole track unplayable in either.

    Re-encoding the track to fix them costs ten minutes on a feature film and
    throws away the 5.1 mix.  This re-encodes only the offending runs and
    passes every other frame through byte for byte - on the recording this was
    written against, 83 frames out of 415,649.

    Returns a (label, detail) note for the export summary, or None if nothing
    needed doing.
    """
    from export import audio_repair, audio_substitute

    tracks = _audio_stream_indexes(ts_path)

    # Survey every track first, so the number of passes is known before the
    # bar starts moving.  survey() walks the file itself and there is nothing
    # to count during it, so it reports busy.
    if progress_cb is not None:
        progress_cb({"phase": "repair_audio", "percent": -1})

    work = []
    for position, _ in enumerate(tracks):
        info = audio_repair.survey(ts_path, position)
        if not info or info["minority"] == 0:
            continue
        share = info["minority"] / max(1, info["total"])
        if share > audio_repair.MAX_REPAIR_SHARE:
            logger.info(
                "Audio track %d changes configuration across %.1f%% of the "
                "cut (%s); that is too much to patch, so it will be "
                "re-encoded in full.", position, share * 100, info["census"],
            )
            continue
        work.append((position, info))

    # Each track that needs work is walked twice - once to plan the
    # replacements, once to write them - so the bar is divided into that many
    # equal spans.  Both walks read the file end to end, which is why equal
    # spans are honest rather than a guess.
    passes = 2 * len(work)
    step = 0

    def span():
        return (step / passes, (step + 1) / passes)

    repaired_tracks, details = 0, []
    for position, info in work:
        logger.info(
            "Audio track %d: %s. Re-encoding the %d frame(s) that differ to "
            "%dch at %d kbps and copying the other %d untouched.",
            position, info["census"], info["minority"], info["dominant"],
            info["bitrate"] // 1000, info["total"] - info["minority"],
        )
        # Payload substitution with every timestamp preserved.  The earlier
        # route rebuilt the track as an elementary stream and remuxed it,
        # which regenerated the timestamps on a uniform grid and erased the
        # gaps a broadcast recording legitimately contains - 2,624 ms of them
        # on the recording this was written against, which is what made the
        # audio drift progressively out of sync.  Nothing here writes a
        # timestamp.
        plan = audio_substitute.plan_repairs(
            ts_path, position, info, cancel_cb=cancel_cb,
            progress_cb=progress_cb, span=span())
        step += 1
        if not plan:
            step += 1                 # its apply pass will not happen
            logger.warning(
                "Audio track %d could not be patched; leaving it as it was.",
                position,
            )
            continue
        tmp = ts_path + ".sub.ts"
        applied = audio_substitute.apply_repairs(
            ts_path, tmp, position, plan, cancel_cb=cancel_cb,
            progress_cb=progress_cb, span=span())
        step += 1
        if applied:
            try:
                os.replace(tmp, ts_path)
            except OSError as exc:
                logger.warning("Couldn't put the repaired audio back: %s", exc)
                _safe_remove(tmp)
                continue
            repaired_tracks += 1
            details.append(
                f"track {position}: {len(plan)} frame(s) re-encoded to "
                f"{info['dominant']}ch"
            )
        else:
            _safe_remove(tmp)

    if not repaired_tracks:
        return None
    logger.info("Audio configuration repaired: %s.", "; ".join(details))
    return (
        NoteText(_NOTE_AUDIO_PATCHED),
        "This recording changes its audio channel configuration part-way "
        "through, which .mp4 and .mkv cannot store. Rather than re-encode "
        "the whole track, only the frames that differed were re-encoded and "
        "upmixed (" + "; ".join(details) + "); everything else was copied "
        "exactly as broadcast."
    )


def _ts_audio_config_varies(ts_path, stream=0):
    """True if the cut's audio changes channel configuration part-way through.

    MPEG-TS carries the configuration in every ADTS frame, so a .ts holding a
    mixed stereo/5.1 broadcast is perfectly valid and plays.  MP4 and Matroska
    both store ONE configuration for the track, so copying such audio into
    either produces a track whose header contradicts most of its frames - the
    file looks right, reports the correct packet count, and is silent.

    Reads ADTS headers only, and stops at the first change, so on a recording
    that does vary this costs almost nothing.  A file that genuinely does not
    vary is read through, which is the case where the answer has to be certain.
    """
    try:
        import av
        container = av.open(ts_path)
    except Exception:
        return False                  # no evidence; leave the decision alone
    # A census, not a first-difference test.  Stopping at the first frame that
    # disagrees means one anomalous frame in a recording that never actually
    # changes condemns the whole export to a ten-minute re-encode - and a
    # broadcast with a little digital breakup has such frames by the dozen.
    # A real configuration change lasts as long as the material it belongs to:
    # the shortest thing worth switching for is a one-second bumper, about 47
    # frames at 1024 samples per frame.  So a configuration has to hold a
    # sustained population before it counts.
    MIN_FRAMES = 25
    try:
        streams = [s for s in container.streams if s.type == "audio"]
        if stream >= len(streams):
            return False
        counts = {}
        for packet in container.demux(streams[stream]):
            if packet.size < 4:
                continue
            head = bytes(memoryview(packet)[:4])
            if head[0] != 0xFF or (head[1] & 0xF0) != 0xF0:
                continue              # not ADTS framing
            config = ((head[2] & 0x01) << 2) | ((head[3] & 0xC0) >> 6)
            counts[config] = counts.get(config, 0) + 1
    except Exception:
        return False
    finally:
        try:
            container.close()
        except Exception:
            pass

    if not counts:
        return False
    census = ", ".join(f"{cfg}ch x{n}" for cfg, n in sorted(counts.items()))
    sustained = sorted(c for c, n in counts.items() if n >= MIN_FRAMES)
    isolated = sum(n for c, n in counts.items() if n < MIN_FRAMES)
    if len(sustained) > 1:
        logger.info(
            "Cut audio changes channel configuration (%s); it cannot be "
            "copied into a single-configuration container.", census,
        )
        return True
    if isolated:
        logger.info(
            "Cut audio channel configuration is constant (%s); ignoring %d "
            "isolated frame(s), which are damage in the recording rather "
            "than a configuration change.", census, isolated,
        )
    else:
        logger.debug("Cut audio channel configuration is constant (%s).",
                     census)
    return False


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
            capture_output=True, text=True).stdout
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


def _audio_codecs(path):
    """``codec_name`` for each audio stream, in order, de-duplicated by index
    (an MPEG-TS file can list a stream once per program)."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index,codec_name",
             "-of", "default=noprint_wrappers=1", path],
            capture_output=True, text=True,
        ).stdout
    except Exception:
        return []
    records = []
    cur = None
    for line in out.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if key == "index":
            cur = {"index": val}
            records.append(cur)
        elif cur is not None:
            cur[key] = val
    seen = set()
    codecs = []
    for rec in records:
        idx = rec.get("index")
        if idx in seen:
            continue
        seen.add(idx)
        codecs.append(rec.get("codec_name", ""))
    return codecs


def _audio_needs_rebuild(source_path):
    """True if the source audio has to be decoded and re-encoded rather than
    stream-copied from a mid-stream cut.

    aac_latm (LATM/LOAS AAC, used by UK DVB H.264 broadcasts) carries its
    decoder config inline, so a copy that begins partway through is undecodable
    and won't mux into MKV/MP4; it must be rebuilt, as VideoReDo does.  The
    decision is taken from the *intact* source rather than from the cut output,
    because a broken LATM cut is unreliable to probe - ffprobe can even mislabel
    it as mp3 - whereas the source codec is always reported correctly."""
    for codec in _audio_codecs(source_path):
        if (codec or "").lower() == "aac_latm":
            return True
    return False


def _has_audio(path):
    """True if the file has at least one audio stream (used to confirm a rebuild
    actually produced audio)."""
    return len(_audio_codecs(path)) > 0


def _container_seconds(path):
    """Container duration in seconds (0.0 if it can't be read)."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True,
        ).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def _audio_stream_seconds(path, track):
    """Length in seconds of audio track `track` alone, or 0.0 if not given."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a:%d" % track,
             "-show_entries", "stream=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True,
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
            capture_output=True, text=True,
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


def _source_start_seconds(source_path):
    """The source container's start time, in seconds.

    Reported in the rebuild log as a diagnostic - it is the origin smartcut
    measures its segment times from (the earliest stream start; on these
    broadcast .ts recordings the audio is muxed a little ahead of the video).
    It is no longer added to the atrim/-ss selection: ffmpeg already rebases
    each input to a zero-based timeline, so the container-relative segment times
    line up on their own.  An earlier version added this value back, which
    pulled the rebuilt sound ahead of the picture by the whole origin on
    captures whose first PTS was not zero (the "out of sync until Quick Stream
    Fixed" bug)."""
    try:
        import av
        with av.open(source_path) as container:
            if container.start_time is not None:
                return container.start_time / 1_000_000.0
            starts = [
                float(s.start_time) * float(s.time_base or 0)
                for s in container.streams
                if s.start_time is not None and s.time_base
            ]
            if starts:
                return min(starts)
    except Exception:
        logger.exception("Could not read source start time")
    return 0.0


def _audio_track_info(source_path):
    """``(channels, profile)`` for each audio stream in the source, in order.

    De-duplicated by stream index, because an MPEG-TS file can list the same
    stream once per program.  ``profile`` lets the rebuild tell an HE-AAC
    (SBR/PS) track - which has to be seeked rather than decoded from the start -
    from an ordinary LC track; ``channels`` picks a sensible per-track bitrate."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index,channels,profile",
             "-of", "default=noprint_wrappers=1", source_path],
            capture_output=True, text=True,
        ).stdout
    except Exception:
        return []
    # ffprobe prints the fields in its own order, so parse key=value rather
    # than relying on column positions.  A new "index=" starts a new stream.
    records = []
    cur = None
    for line in out.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if key == "index":
            cur = {"index": val}
            records.append(cur)
        elif cur is not None:
            cur[key] = val
    seen = set()
    info = []
    for rec in records:
        idx = rec.get("index")
        if idx in seen:
            continue
        seen.add(idx)
        try:
            ch = int(rec.get("channels", "0"))
        except ValueError:
            ch = 0
        info.append((ch, rec.get("profile", "")))
    return info


def _audio_track_starts(source_path):
    """Per-track audio stream start PTS in seconds (``None`` where unknown).

    A sibling of ``_audio_track_info`` used only for the rebuild's sync
    diagnostics: the audio rebuild anchors every track on the container origin,
    so logging each track's own start PTS makes a track whose start differs
    from that origin - the one case the container-relative anchor wouldn't suit
    - visible in the log.  De-duplicated by stream index like the sibling, as a
    .ts file can list the same stream once per program.
    """
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index,start_time",
             "-of", "default=noprint_wrappers=1", source_path],
            capture_output=True, text=True,
        ).stdout
    except Exception:
        return []
    records = []
    cur = None
    for line in out.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if key == "index":
            cur = {"index": val}
            records.append(cur)
        elif cur is not None:
            cur[key] = val
    starts = []
    seen = set()
    for rec in records:
        idx = rec.get("index")
        if idx in seen:
            continue
        seen.add(idx)
        try:
            starts.append(float(rec["start_time"]))
        except (KeyError, ValueError):
            starts.append(None)
    return starts


def _verify_audio_sync(out_path, source_path, scene_start_rel):
    """Post-export sanity check: confirm the rebuilt audio lines up with the
    source at the first cut, and log the measured offset.

    Run only when the ``verify_audio_sync`` setting is on - it decodes two short
    audio windows and cross-correlates them, so it adds a couple of seconds and
    is off by default.  ``scene_start_rel`` is the first kept scene's start in
    the source's container-relative (zero-based) seconds - the same timeline
    ffmpeg's ``-ss`` seeks on - so the exported audio's start should line up
    with the source there.  A small residual (under ~60 ms) is expected because
    the rebuild re-encodes to AAC, whose priming delay shifts the start by up to
    a frame; anything larger means the picture and sound have parted company.
    """
    try:
        import numpy as np
        sr = 8000

        def decode(path, ss, dur):
            cmd = ["ffmpeg", "-v", "error"]
            if ss is not None:
                cmd += ["-ss", f"{ss:.3f}"]
            cmd += ["-i", path, "-map", "0:a:0", "-t", f"{dur:.3f}",
                    "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
            raw = subprocess.run(cmd, capture_output=True).stdout
            return np.frombuffer(raw, dtype=np.float32)

        scene_start_rel = max(0.0, float(scene_start_rel))
        out_a = decode(out_path, None, 6.0)            # exported audio, from its start
        src_ss = max(0.0, scene_start_rel - 3.0)       # source window around the cut
        src_a = decode(source_path, src_ss, 12.0)
        if out_a.size < sr or src_a.size < sr:
            logger.info("Audio sync check: too little audio to measure; skipped.")
            return

        probe = out_a[:sr * 4]
        probe = probe - probe.mean()
        window = src_a - src_a.mean()
        if probe.size > window.size:
            probe = probe[:window.size]
        corr = np.correlate(window, probe, mode="valid")
        if corr.size == 0:
            logger.info("Audio sync check: correlation window empty; skipped.")
            return
        measured_lag = int(np.argmax(corr)) / sr
        expected_lag = scene_start_rel - src_ss        # where the start should land
        offset = measured_lag - expected_lag

        if abs(offset) <= 0.060:
            logger.info(
                "Audio sync check: first cut in sync (measured offset %+.3fs, "
                "within AAC re-encode tolerance).", offset,
            )
        else:
            logger.warning(
                "Audio sync check: first cut OFF by %+.3fs - the rebuilt audio "
                "does not line up with the source at the cut.", offset,
            )
    except Exception:
        logger.exception("Audio sync check could not be run")


def _graft_one_track_audio(source_path, track_idx, scene_times, offsets,
                           out_path, origin_seconds):
    """Build a single grafted audio track: copy the source's own audio packets
    for the kept scene ranges and re-stamp them onto a continuous, zero-based
    output timeline anchored to the video offsets.  No decode, no re-encode -
    the broadcast AAC-LATM frames are passed through byte-for-byte.

    ``origin_seconds`` is the *shared* container origin all tracks are measured
    against (the same zero-point scene_times use).  It must NOT be each track's
    own start time: the audio streams in a .ts can begin ~0.1s apart, so anchor
    a secondary track to its own start and it lands offset from the picture.
    Anchoring every track to one common origin keeps them locked together and to
    the video.

    Returns the number of packets written (0 means nothing matched).
    """
    import av  # PyAV - already a smartcut dependency

    from smartcut.open_options import warm_audio_parameters

    written = 0
    with av.open(source_path) as inp:
        if track_idx >= len(inp.streams.audio):
            return 0
        astream = inp.streams.audio[track_idx]
        # A late-starting AD track reads 0 Hz / 0 channels until FFmpeg has
        # seen a couple of its packets, and add_stream_from_template below is
        # refused for it - which failed the whole graft and re-encoded every
        # track instead.
        warm_audio_parameters(inp, [astream])
        tb = astream.time_base

        with av.open(out_path, "w", format="mpegts") as out:
            ostream = out.add_stream_from_template(astream)
            out_tb = ostream.time_base

            for pkt in inp.demux(astream):
                if pkt.pts is None:
                    continue
                t = float(pkt.pts * tb) - origin_seconds
                # Which kept scene does this packet's timestamp fall in?
                for (a, b), off in zip(scene_times, offsets):
                    a = float(a)
                    b = float(b)
                    if a <= t < b:
                        new_t = (t - a) + off
                        new_pts = int(round(new_t / float(out_tb)))
                        pkt.stream = ostream
                        pkt.pts = new_pts
                        pkt.dts = new_pts
                        out.mux(pkt)
                        written += 1
                        break
    return written


def _graft_source_audio(video_path, source_path, scene_times, n_audio,
                        progress_cb=None, cancel_cb=None):
    """Replace ``video_path``'s audio with a LOSSLESS copy of the source audio
    for the kept scene ranges - the broadcast AAC-LATM frames copied straight
    through (never decoded or re-encoded) and muxed onto the untouched video,
    matching VideoReDo's lossless audio cutting.

    Where :func:`_rebuild_audio_from_source` decodes and re-encodes the audio
    (sample-accurate but lossy, and adding the AAC encoder's ~one-frame priming
    delay), this copies the source's *own* audio packets.  Each kept range's
    packets are selected by their timestamp and re-stamped onto a continuous,
    zero-based output timeline anchored to the cumulative *video* duration of the
    preceding scenes, so the sound tracks the picture with no cumulative drift
    across the cuts.  The audio cut lands within one AAC frame (~21ms) of the
    video cut, which is exactly what a lossless cut must do - you cannot trim
    mid-frame without re-encoding - and is how VideoReDo behaves.

    Every usable audio track is grafted (each gets its own output stream copied
    from the source's parameters); a malformed secondary track (e.g. a 0-channel
    descriptions track) is skipped, as for the straight passthrough.  Returns
    the number of tracks grafted (0 on failure).  The caller verifies the result
    (for more than one track, that every track decodes) and falls back to the
    re-encode rebuild if it does not, so a stream this cannot graft cleanly is
    never shipped.
    """
    if not scene_times:
        return 0

    # Per-scene cumulative video offset: scene i's audio starts where the video
    # of all the earlier scenes ends, so the two stay locked together.
    durs = [float(b) - float(a) for a, b in scene_times]
    offsets = [sum(durs[:i]) for i in range(len(scene_times))]

    usable = _usable_audio_tracks(source_path, n_audio)
    if not usable:
        logger.warning("Audio graft: no usable audio tracks found.")
        return 0

    # Every usable track is grafted against one shared container origin (below),
    # which keeps them locked to each other and to the video - so a secondary
    # track (typically audio description on Channel 4 HD) stays in sync.  A
    # packet copy lands each track's audio within one AAC frame (~21ms) of the
    # video cut, exactly as a lossless cut must.  The caller verifies the result
    # (for more than one track, that *every* track decodes) and falls back to
    # the re-encode rebuild if anything is off, so a stream this cannot graft
    # cleanly is never shipped.

    # One shared origin for every track, taken from the primary (first usable)
    # track, so all tracks stay locked to each other and to the scene_times
    # timeline.  On these broadcast .ts the audio defines the container origin,
    # which is why the primary track's start is the right zero-point; using each
    # track's own start would shift any secondary track out of sync.
    origin_seconds = 0.0
    try:
        import av
        with av.open(source_path) as _probe:
            a0 = _probe.streams.audio[usable[0]]
            if a0.start_time is not None:
                origin_seconds = float(a0.start_time * a0.time_base)
    except Exception:
        origin_seconds = _source_start_seconds(source_path)

    if progress_cb is not None:
        progress_cb({"percent": -1, "phase": "graft_audio"})

    logger.info(
        "Grafting broadcast audio losslessly for %d track(s) %s across %d "
        "scene(s) (copy - no re-encode, origin %.3fs).",
        len(usable), ", ".join(str(t) for t in usable), len(scene_times),
        origin_seconds,
    )

    tmp_tracks = []
    try:
        for t in usable:
            if cancel_cb is not None and cancel_cb():
                return 0
            tmp = video_path + (".graft_a%d.ts" % t)
            try:
                n = _graft_one_track_audio(
                    source_path, t, scene_times, offsets, tmp,
                    origin_seconds,
                )
            except Exception:
                logger.exception("Audio graft failed on track %d", t)
                _safe_remove(tmp)
                return 0
            if n <= 0:
                logger.warning(
                    "Audio graft: track %d produced no packets.", t
                )
                _safe_remove(tmp)
                return 0
            tmp_tracks.append(tmp)
            logger.info("  track %d: grafted %d audio packets.", t, n)

        # Mux every grafted track onto the untouched cut video in one copy pass,
        # trimmed to the video's own length so no stray audio frame hangs past
        # the picture.
        vdur = _container_seconds(video_path)
        out_tmp = video_path + ".grafted.ts"
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-i", video_path]
        for tmp in tmp_tracks:
            cmd += ["-i", tmp]
        cmd += ["-map", "0:v"]
        for i in range(len(tmp_tracks)):
            cmd += ["-map", "%d:a" % (i + 1)]
        # The cut's subtitles come from the video input, and are dropped if
        # nothing names them.
        cmd += ["-map", "0:s?", "-c", "copy"]
        if vdur > 0:
            cmd += ["-t", "%.3f" % vdur]
        cmd += ["-muxpreload", "0", "-muxdelay", "0", out_tmp]

        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0 or not os.path.exists(out_tmp):
            tail = (res.stderr or "").strip().splitlines()
            logger.warning(
                "Audio graft mux failed (rc=%s): %s",
                res.returncode, tail[-1] if tail else "(no error output)",
            )
            _safe_remove(out_tmp)
            return 0

        os.replace(out_tmp, video_path)
        logger.info(
            "Audio graft complete (lossless broadcast audio kept, %d track%s).",
            len(tmp_tracks), "" if len(tmp_tracks) == 1 else "s",
        )
        return len(tmp_tracks)
    finally:
        for tmp in tmp_tracks:
            _safe_remove(tmp)


def _rebuild_audio_from_source(video_path, source_path, scene_times,
                               n_audio, progress_cb=None, cancel_cb=None,
                               report=None):
    """Replace ``video_path``'s audio by re-encoding the source audio for the
    kept scene time-ranges and muxing it onto the (untouched) video.

    Needed for audio that can't be stream-copied from a mid-stream start - most
    notably aac_latm (LATM/LOAS AAC), whose decoder config is carried inline, so
    a copy that begins after a config frame is undecodable.  Decoding and
    re-encoding (as VideoReDo does) gives every output a valid header.

    ``scene_times`` are (start, end) seconds as smartcut reports them, measured
    from the source container start.  They are used to drive ``atrim`` (and the
    ``-ss`` seek) directly, with *no* origin added back: ffmpeg shifts every
    input down to a zero-based timeline (it subtracts the container start before
    the filtergraph and before an input ``-ss``), so a container-relative time
    is exactly what those selectors expect.  Adding the container start back
    double-counted it, pulling the rebuilt sound ahead of the picture by the
    whole origin (e.g. 1.4s) on captures whose first PTS was not zero - the
    classic "in sync once Quick Stream Fixed, out of sync raw" symptom, since a
    QSF rebases the origin to zero and so happened to add nothing.  Ordinary
    tracks are all rebuilt, so a multi-track file (e.g. a 5.1 track plus a
    stereo track) keeps them, each re-encoded at a bitrate matched to its
    channels; HE-AAC (SBR/PS) tracks are skipped, as they cannot be re-encoded
    in sync.

    Two ffmpeg quirks shape how each track is read:

    * An HE-AAC (SBR/PS) track decoded continuously from the file start goes
      silent after the first few minutes, so those tracks are read from a
      per-scene ``-ss`` seek instead.
    * An aac_latm track carries its channel layout inline, which a seek would
      skip past (a 5.1 track would collapse to stereo), so ordinary tracks are
      decoded from the start and trimmed with ``atrim`` - which is also frame
      accurate, keeping them perfectly in sync.

    ``progress_cb``, if given, receives the usual phase dicts so the UI can show
    this (potentially slow) decode pass moving rather than a frozen "Verifying
    output".  Returns True on success.
    """
    info = _audio_track_info(source_path)
    n_tracks = n_audio if n_audio and n_audio > 0 else max(1, len(info))
    n_scenes = len(scene_times)

    def is_sbr(t):
        prof = info[t][1] if t < len(info) else ""
        return bool(prof) and "HE" in prof.upper()

    def chans(t):
        ch = info[t][0] if t < len(info) else 0
        return ch if ch > 0 else 2

    # An HE-AAC (SBR/PS) track cannot be re-encoded in sync: decoded from the
    # start it falls silent after a few minutes, and decoded from a seek its
    # SBR framing drifts by seconds.  Rather than ship a drifting or silent
    # track we leave those out (a Quick Stream Fix drops them too).  If *every*
    # track is SBR we still rebuild them all, so the video keeps some audio.
    build_tracks = [t for t in range(n_tracks) if not is_sbr(t)]
    if not build_tracks:
        build_tracks = list(range(n_tracks))
    skipped = [t for t in range(n_tracks) if t not in build_tracks]
    if skipped:
        logger.warning(
            "Skipping audio track(s) %s during rebuild: HE-AAC (SBR) audio "
            "cannot be re-encoded in sync from a mid-stream cut.",
            ", ".join(str(t) for t in skipped),
        )

    need_seek = any(is_sbr(t) for t in build_tracks)
    if report is not None:
        report["tracks"] = list(build_tracks)    # source positions, in order

    # Sync diagnostics (a few lines, not per-frame): record how each rebuilt
    # track is anchored, so should the picture and sound ever part company the
    # log alone shows what was selected.  ffmpeg's atrim/-ss work on the
    # container-rebased (zero-based) timeline, so each scene's container-relative
    # start *is* the selector; the absolute source video PTS it maps to is
    # (start + container origin).  A track whose own start PTS differs from that
    # origin is flagged, as the shared container-relative anchor assumes they
    # match (they do on these broadcast .ts captures, where audio defines the
    # origin).
    if scene_times:
        container_origin = _source_start_seconds(source_path)
        track_starts = _audio_track_starts(source_path)
        s0 = float(scene_times[0][0])
        e0 = float(scene_times[0][1])
        logger.info(
            "Audio rebuild sync: container origin %.3fs; first kept scene "
            "%.3f-%.3fs -> source video PTS %.3f-%.3fs; rebuilding track(s) %s.",
            container_origin, s0, e0,
            s0 + container_origin, e0 + container_origin,
            ", ".join(str(t) for t in build_tracks) or "none",
        )
        for t in build_tracks:
            ts = track_starts[t] if t < len(track_starts) else None
            if ts is None:
                logger.info(
                    "  track %d: atrim anchor %.3fs (stream start unknown).",
                    t, s0,
                )
                continue
            drift = ts - container_origin
            if abs(drift) < 0.005:
                logger.info(
                    "  track %d: atrim anchor %.3fs, stream start %.3fs "
                    "(aligned with origin).", t, s0, ts,
                )
            else:
                logger.warning(
                    "  track %d: stream start %.3fs differs from container "
                    "origin %.3fs by %+.3fs - watch this track for drift.",
                    t, ts, container_origin, drift,
                )

    # input 0 is the video; input 1 is the source decoded from the start (used
    # to atrim ordinary tracks accurately).  When an SBR track is present we add
    # one extra seeked source input per scene, used only by those tracks.
    tmp = video_path + ".audiofix.ts"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", video_path,
        "-i", source_path,
    ]
    seek_base = 2
    total_seconds = 0.0
    for (s, e) in scene_times:
        total_seconds += max(0.0, float(e) - float(s))
    if need_seek:
        for (s, e) in scene_times:
            # ffmpeg's input -ss is itself zero-based (it seeks relative to the
            # container start), so the container-relative scene time is used as
            # is - adding the origin back would seek too far in by that amount.
            a = max(0.0, float(s))
            dur = max(0.0, float(e) - float(s))
            cmd += ["-ss", f"{a:.6f}", "-t", f"{dur:.6f}", "-i", source_path]

    # Build, per kept track, a concatenation of its scenes.
    parts = []
    out_labels = []
    for t in build_tracks:
        seg_labels = []
        for si, (s, e) in enumerate(scene_times):
            lbl = f"a{t}_{si}"
            if is_sbr(t):
                # Seeked input already bounds the scene; just zero its PTS.
                parts.append(f"[{seek_base + si}:a:{t}]asetpts=PTS-STARTPTS[{lbl}]")
            else:
                # atrim works on the same zero-based timeline ffmpeg rebases
                # the input to, so the container-relative scene times are the
                # correct selectors; no origin is added back.
                a = max(0.0, float(s))
                b = max(0.0, float(e))
                parts.append(
                    f"[1:a:{t}]atrim={a:.6f}:{b:.6f},asetpts=PTS-STARTPTS[{lbl}]"
                )
            seg_labels.append(f"[{lbl}]")
        parts.append(
            "".join(seg_labels)
            + f"concat=n={n_scenes}:v=0:a=1[aout{t}]"
        )
        out_labels.append(f"[aout{t}]")

    filt = ";".join(parts)

    # Tell the UI we've moved on to the audio rebuild straight away, so the
    # phase label changes the moment the (slow) decode begins.
    if progress_cb is not None:
        progress_cb({
            "percent": 1,
            "phase": "rebuild_audio",
            "scene": 1,
            "total_scenes": 1,
        })

    cmd += ["-filter_complex", filt, "-map", "0:v", "-map", "0:s?"]
    for t in build_tracks:
        cmd += ["-map", f"[aout{t}]"]
    cmd += ["-c:v", "copy", "-c:a", "aac", "-c:s", "copy"]
    for out_idx, t in enumerate(build_tracks):
        # ~64 kbps per channel (so stereo ~128k, 5.1 ~384k), floored at 128k.
        cmd += [f"-b:a:{out_idx}", f"{max(128, chans(t) * 64)}k"]
    # Without this the MPEG-TS muxer's interleave buffer silently corrupts the
    # second AAC track (it ends up reporting 0 channels); -max_interleave_delta 0
    # keeps every track intact when there is more than one.
    cmd += ["-max_interleave_delta", "0"]
    cmd += ["-progress", "pipe:1", tmp]

    try:
        # stderr to a temp file, never a pipe - see utils/proc.py.
        proc, err_file = popen_progress(cmd)
        try:
            for line in proc.stdout:
                if cancel_cb is not None and cancel_cb():
                    proc.kill()
                    proc.wait()
                    if os.path.exists(tmp):
                        try:
                            os.remove(tmp)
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
                        "phase": "rebuild_audio",
                        "scene": 1,
                        "total_scenes": 1,
                    })
            err = read_stderr(err_file)
        finally:
            proc.wait()

        if proc.returncode != 0:
            raise ExportError((err or "").strip() or "ffmpeg failed")

        os.replace(tmp, video_path)
        return True
    except _Cancelled:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise
    except Exception:
        logger.exception("Audio rebuild failed")
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False


def _reencode_cut_audio_to_aac(cut_path, bitrate, cancel_cb=None):
    """Re-encode the cut's audio to AAC in place, video and subtitles copied.

    Used when a profile asks for re-encoded audio rather than the lossless
    broadcast copy.  ``bitrate`` of 0 means automatic (the encoder's own
    default).  The result is plain ADTS AAC, which mkvmerge stores as native
    A_AAC and which every player reads - the universally-compatible option for
    streams (like Channel 4 HD) whose LATM copy some hardware players reject.

    Returns True on success; on failure the original cut is left untouched so
    the caller can fall back to rebuilding the audio from source.
    """
    # The cut's own container, not always a .ts: since item 1q a cut bound
    # for .mkv can be Matroska, and writing this pass out as a transport
    # stream would drop the very subtitles that intermediate exists to keep.
    tmp = cut_path + ".aac" + (os.path.splitext(cut_path)[1] or ".ts")
    cmd = [
        "ffmpeg", "-y", "-i", cut_path,
        # Subtitles too.  Every one of these rebuild passes names the
        # streams it wants, and a stream nobody names is dropped: this one
        # silently threw away a recording's DVB subtitles, and the user only
        # found out by watching the export.  "?" so a recording without them
        # still works.
        "-map", "0:v?", "-map", "0:a", "-map", "0:s?",
        "-c:v", "copy", "-c:a", "aac", "-c:s", "copy",
    ]
    if bitrate:
        cmd += ["-b:a", "%dk" % bitrate]
    cmd += [*subtitle_flags(cut_path, tmp), tmp]     # see export/sub_flags.py
    try:
        result = _run_cancellable(cmd, cancel_cb=cancel_cb)
    except _Cancelled:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    if result.returncode == 0 and os.path.exists(tmp) and _has_audio(tmp):
        os.replace(tmp, cut_path)
        return True
    if os.path.exists(tmp):
        os.remove(tmp)
    return False


# Subtitle codecs a transport stream can carry.  Everything else - a rip's
# PGS, SubRip or ASS - has nowhere to live in a .ts.
TS_SUBTITLE_CODECS = ("dvb_subtitle", "dvb_teletext")
# Video a transport stream carries - see the intermediate choice in
# _export_ranges().
TS_VIDEO_CODECS = ("h264", "hevc", "mpeg2video", "mpeg1video")

# The summary's "<headline> - see logs".  A template rather than a pasted-on
# suffix, so the dialog can translate both halves.
_SEE_LOGS = QT_TRANSLATE_NOOP("ExportNotes", "%s - see logs")

# Headlines for the summary's notes and errors, marked here for translation
# (see utils/note_text.py).  The log keeps the English; the dialog shows them
# in the user's language.  Counted ones come as (one, many) pairs.
_NOTE_SUBS_LOST = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle track not carried over"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle tracks not carried over"),
)
_NOTE_SUBS_UNCOPYABLE = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle track could not be copied"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle tracks could not be copied"),
)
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
_NOTE_AUDIO_PATCHED = QT_TRANSLATE_NOOP("ExportNotes", "a few audio frames were re-encoded")
_NOTE_MP4_NO_AUDIO = QT_TRANSLATE_NOOP("ExportNotes", "audio missing from the MP4")
_NOTE_MKV_NO_AUDIO = QT_TRANSLATE_NOOP("ExportNotes", "audio missing from the MKV")
_NOTE_MKV_AUDIO_UNPLAYABLE = QT_TRANSLATE_NOOP("ExportNotes", "the MKV's audio may not play")
_NOTE_ADJUST_FAILED = QT_TRANSLATE_NOOP("ExportNotes", "audio adjustment not applied")
_NOTE_NO_AUDIO = QT_TRANSLATE_NOOP("ExportNotes", "output has no audio")
_NOTE_REPACKAGED = QT_TRANSLATE_NOOP("ExportNotes", "repackaged audio")
_NOTE_COVER_LOST = QT_TRANSLATE_NOOP("ExportNotes", "cover picture not carried over")
_NOTE_SHORTER = QT_TRANSLATE_NOOP("ExportNotes", "output ~%.1fs shorter than the edit")
_NOTE_LONGER = QT_TRANSLATE_NOOP("ExportNotes", "output ~%.1fs longer than the edit")
_NOTE_LEAD_IN = QT_TRANSLATE_NOOP(
    "ExportNotes", "first %.1fs left out - before the recording's first keyframe")
_NOTE_RECODE_FAILED = QT_TRANSLATE_NOOP(
    "ExportNotes",
    "video could not be re-encoded - the file is in the original codec, "
    "not the one the profile asked for")

# Names a user knows, for the summary's notes; ffprobe's codec name otherwise.
_SUBTITLE_NAMES = {
    # ffprobe's codec names, then PyAV's decoder names for the same things
    # (dvb_subtitles.subtitle_kinds() reports those).
    "dvb_subtitle": "DVB",
    "dvb_teletext": "teletext",
    "hdmv_pgs_subtitle": "PGS",
    "dvbsub": "DVB",
    "pgssub": "PGS",
    "dvdsub": "DVD",
    "libzvbi_teletextdec": "teletext",
    "dvd_subtitle": "DVD",
    "subrip": "SubRip",
    "ass": "ASS",
    "mov_text": "MP4 text",
}


# Teletext subtitle page types (EN 300 468, teletext_descriptor): 2 is
# "teletext subtitle page", 5 the same for the hard of hearing.  Type 1 -
# the initial page, page 100 - is the information service.
_TELETEXT_SUBTITLE_TYPES = (2, 5)
_TEXT_SUBTITLE_CODECS = ("subrip", "ass", "ssa", "text", "webvtt", "mov_text")


def _note_mkv_teletext(source_path, source_subs, out_path, notes):
    """Say so when a recording's teletext did not make it into an .mkv.

    Matroska cannot hold teletext itself; mkvmerge turns its subtitle pages
    into text subtitles, and that is all an .mkv can keep of it.  Teletext
    carrying only the information pages - page 100 and the like, as two
    German recordings from a Panasonic Blu-ray recorder do (issue #12,
    2026-11-15) - has nothing to turn into subtitles, so it was left out
    with no word in the summary.  "Keep every stream unless there is a real
    reason, and then SAY so."
    """
    teletext_count = sum(1 for c in source_subs if c in ("dvb_teletext",
                                                          "libzvbi_teletextdec"))
    if not teletext_count:
        return
    try:
        out_text = sum(1 for c in _subtitle_codecs(out_path)
                       if c in _TEXT_SUBTITLE_CODECS)
    except Exception:
        return
    if out_text:
        # mkvmerge made subtitles from it; nothing was lost that an .mkv
        # could have held.
        return
    has_subtitle_pages = None
    try:
        from smartcut.ts_teletext import teletext_streams
        descriptors = teletext_streams(source_path)
        if descriptors:
            has_subtitle_pages = any(
                (desc[2 + i + 3] >> 3) in _TELETEXT_SUBTITLE_TYPES
                for desc in descriptors.values()
                for i in range(0, len(desc) - 2, 5)
                if 2 + i + 3 < len(desc))
    except Exception:
        has_subtitle_pages = None
    if has_subtitle_pages is False:
        why = ("This recording's teletext has only information pages and "
               "no subtitle pages, so there was nothing to keep.")
    else:
        why = "No subtitles could be taken from this recording's teletext."
    notes.append((
        counted(teletext_count, *_NOTE_SUBS_LOST),
        "An .mkv cannot hold teletext itself, only subtitles taken from its "
        "subtitle pages. %s A .ts save keeps the teletext as it is." % why,
    ))
    logger.info("MKV output: the recording's teletext is not in it. %s", why)


def _carry_text_subtitles(source_path, out_path, out_kind, keep_ranges,
                          frame_index, fps, segment_durations,
                          cancel_cb=None):
    """Add the source's MP4 text subtitles to the finished file.

    See export/text_subs.py for why they are carried outside the cut.  Each
    kept scene is placed on the source's own clock from the frame index, as
    the chapter marks are, and starts in the output where the scenes before
    it end.  Returns None when they were kept (or there were none), and
    otherwise the reason, in English.
    """
    from export import text_subs
    tracks = text_subs.text_tracks(source_path)
    if not tracks:
        return None

    def run(cmd):
        return _run_cancellable(cmd, cancel_cb=cancel_cb)

    try:
        num, den = frame_index.time_base
        base = frame_index.start_pts * num / den
        spans = []
        offset = 0.0
        for (a, b), duration in zip(keep_ranges, segment_durations):
            start = base + frame_index.seconds_of(a)
            if b + 1 < frame_index.frame_count:
                end = base + frame_index.seconds_of(b + 1)
            else:
                end = base + frame_index.seconds_of(b) + 1.0 / fps
            spans.append((start, end, offset))
            offset += float(duration)
    except Exception as exc:
        return "the kept scenes could not be timed (%s)" % exc
    # Where the picture starts in the finished file.  A cut written through
    # a transport stream starts its first picture a frame or two in (B-frame
    # delay - 0.08s on a typical H.264 .mp4), and the captions must start
    # from the same point to stay on their pictures.  An .mkv starts at 0.
    out_start = _video_start_seconds(out_path)
    spans = [(a, b, o + out_start) for a, b, o in spans]

    kept_tracks, srt_paths = [], []
    try:
        for n, track in enumerate(tracks):
            try:
                cues = text_subs.read_cues(
                    source_path, track["index"],
                    out_path + ".subs%d.src.tmp.srt" % n, run=run)
            except _Cancelled:
                raise
            except Exception as exc:
                return str(exc)
            placed = text_subs.map_cues(cues, spans)
            # Counted by caption, not by piece: one spanning a cut is placed
            # twice but is still one caption.
            kept = sum(1 for cue in cues if text_subs.map_cues([cue], spans))
            logger.info(
                "MP4 text subtitle track %d (%s): %d of %d caption(s) fall "
                "in the kept scenes.", n + 1, track["language"] or "no "
                "language", kept, len(cues))
            if not placed:
                # Nothing of it is left to show; an empty track would only
                # be a track that never says anything.
                continue
            srt = out_path + ".subs%d.tmp.srt" % n
            text_subs.write_srt(placed, srt)
            kept_tracks.append(track)
            srt_paths.append(srt)
        if not kept_tracks:
            logger.info("No MP4 text subtitles fall in the kept scenes; "
                        "none added.")
            return None
        why = text_subs.add_to_output(
            out_path, out_kind, kept_tracks, srt_paths,
            mkvmerge=_mkvmerge_exe() if out_kind == "mkv" else None,
            run=run)
        if why is None:
            logger.info("MP4 text subtitles kept: %d track(s)%s.",
                        len(kept_tracks),
                        ", as SubRip" if out_kind == "mkv" else "")
        elif cancel_cb is not None and cancel_cb():
            raise _Cancelled()
        return why
    finally:
        for srt in srt_paths:
            _safe_remove(srt)


def _video_start_seconds(path):
    """The first picture's time in `path`, in seconds; 0 if unknown."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "V:0",
             "-show_entries", "stream=start_time", "-of", "json", path],
            capture_output=True, text=True, timeout=60,
        ).stdout
        streams = json.loads(out or "{}").get("streams", [])
        return max(0.0, float(streams[0].get("start_time") or 0.0))
    except (OSError, ValueError, IndexError, TypeError,
            subprocess.SubprocessError):
        return 0.0


def _subtitle_codecs(path):
    """Every subtitle codec in `path`, in stream order, once per stream.

    A transport stream lists each stream twice in ffprobe's output - under
    its programme and again on its own - so this keys on the stream index.
    Reading the lines as they came counted every broadcast subtitle track
    twice, and a summary note said "2 subtitle tracks" for a recording with
    one.
    """
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index,codec_name", "-of", "csv=p=0",
             path],
            capture_output=True, text=True).stdout
    except Exception:
        logger.debug("Could not read %s's subtitle streams", path,
                     exc_info=True)
        return []
    codecs = {}
    for line in out.splitlines():
        index, _, codec = line.strip().partition(",")
        if index.isdigit() and codec:
            codecs.setdefault(int(index), codec)
    return [codecs[i] for i in sorted(codecs)]


def _drop_empty_audio(ts_path, cancel_cb=None):
    """Remove from `ts_path` any audio track _unwritable_audio_streams()
    finds empty, copying everything else exactly.  Returns the positions
    (a:0, a:1 ...) of the tracks that went; on any failure the file is left
    as it was and nothing is returned."""
    dead = _unwritable_audio_streams(ts_path)
    if not dead:
        return []
    tmp = ts_path + ".live.ts"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        *DEEP_PROBE, "-i", ts_path,
        "-map", "0", "-map", "-0:d", "-ignore_unknown",
    ]
    for a in dead:
        cmd += ["-map", "-0:a:%d" % a]
    # The same copy as the .ts finishing step uses - see
    # _finalise_ts_audio_meta() for why -copyts and the interleave window.
    cmd += ["-c", "copy", "-copyts",
            "-max_interleave_delta", "60000000",
            "-muxpreload", "0", "-muxdelay", "0", "-f", "mpegts", tmp]
    res = _run_cancellable(cmd, cancel_cb=cancel_cb)
    if res.returncode != 0 or not os.path.exists(tmp) or \
            os.path.getsize(tmp) == 0:
        _safe_remove(tmp)
        logger.warning("Could not leave out %d empty audio track(s) (ffmpeg "
                       "rc=%s): %s", len(dead), res.returncode,
                       (res.stderr or "").strip()[-300:])
        return []
    os.replace(tmp, ts_path)
    logger.info(
        "Dropping %d empty audio track(s) before building the .mkv: the "
        "broadcaster registered them but transmitted nothing in the kept "
        "section.", len(dead))
    return dead


def _unwritable_audio_streams(path):
    """Audio streams in `path` that ffmpeg cannot write out.

    A broadcast .ts often carries an audio-description PID that is only
    transmitted during some programmes.  Cut a section where it carries nothing
    and the track survives into the output as a stream with no sample rate and
    no channel count - ffmpeg cannot even identify the codec reliably.  Asked
    to remux such a file it refuses outright with "Error opening output files:
    Invalid argument", which fails the whole step for the sake of a track
    holding nothing.

    The probe has to be deep, though, and was not.  An audio description track
    is SPARSE, not absent: it falls silent during continuity and advert breaks
    and starts again with the programme.  A cut beginning in one of those gaps
    has its first AD packet half a minute in, and a default probe gives up
    long before reaching it - so a track full of audio reads as 0 Hz, 0
    channels and was dropped here as empty.  That silently cost the export a
    real audio description track, which is the opposite of what this function
    is for.  With DEEP_PROBE the genuinely empty tracks still report nothing
    and are still excluded.

    Quick Stream Fix has always excluded these on the way in; this is the same
    test applied on the way out.  Returns audio-relative indices (a:0, a:1 …),
    which is what ffmpeg's -map negation wants.
    """
    dead = []
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", *DEEP_PROBE, "-select_streams", "a",
             "-show_entries", "stream=index,sample_rate,channels",
             "-of", "csv=p=0", path],
            capture_output=True, text=True,
        ).stdout
    except OSError:
        return dead

    seen = set()
    pos = 0
    for line in out.splitlines():
        parts = line.split(",")
        if len(parts) < 3:
            continue
        idx = parts[0]
        if idx in seen:          # .ts lists streams once per program
            continue
        seen.add(idx)
        rate, chans = parts[1].strip(), parts[2].strip()
        if rate in ("", "0", "N/A") or chans in ("", "0", "N/A"):
            dead.append(pos)
        pos += 1
    return dead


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
            capture_output=True, text=True,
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
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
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
                capture_output=True, text=True,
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


def _finalise_ts_audio_meta(path, ad_source=None, progress_cb=None,
                            audio_sources=None):
    """Restore the source's audio dispositions/language on a finished .ts.

    The lossless cut and the audio graft drop the MPEG-TS descriptor that
    flags an audio-description track (and can drop the language on grafted
    tracks), so if the original recording carried any audio dispositions we
    re-state them here with a quick stream-copy remux, mirroring the source
    faithfully - no track names invented (see _ffmpeg_audio_meta_args).

    It also restores the broadcaster's SERVICE NAME.  ffmpeg's MPEG-TS muxer
    writes its own SDT when it is not told otherwise, so every exported .ts
    claimed to be "Service01" from provider "FFmpeg" - it no longer said which
    channel it came from, and said it was the same channel as every other
    export.  Chalkline keys learned logos on that name, so correcting a
    detection on an exported .ts taught the store under "Service01" and would
    then look that mask up for a recording off any other channel.  Exactly the
    fault fixed in the Quick Stream Fix repair, in a second place.

    Interleaving is now handled inside smartcut as it muxes, so this is no
    longer needed to fix packet ordering; the remux keeps a generous
    interleave window anyway as cheap insurance for the graft path (which muxes
    audio separately).
    Returns True if the file was rewritten, False if it was left untouched.
    """
    meta = (_source_audio_meta(ad_source, sources=audio_sources)
            if ad_source else [])
    service_name, service_provider, service_id = (
        _source_service(ad_source) if ad_source else ("", "", None))

    # "Service01" is not a channel name, it is ffmpeg's placeholder for the
    # absence of one - the very thing being fixed here.  A source that carries
    # it has nothing to restore, and copying it forward would remux every such
    # export for no gain.  Same test Chalkline uses to decide a name is not
    # worth learning against.
    if service_name and _GENERIC_SERVICE.match(service_name):
        service_name, service_provider = "", ""

    # The SERVICE ID matters on its own, and is kept even when there is no
    # name.  The two PVRs lose opposite halves of the picture, and Chalkline's
    # channel_key() is built around that: Tvheadend renumbers the program to 1
    # but writes an SDT, so the NAME survives; Jellyfin writes no SDT but
    # passes the original PAT through, so the SERVICE ID survives as the
    # program number.  Either one is a usable key.
    #
    # ffmpeg's muxer defaults the service id to 1 when it is not told
    # otherwise, so remuxing a Jellyfin recording renumbered 17603 to 1 and
    # threw its only identifier away - the export could no longer be keyed to
    # a channel at all.  Measured on a synthetic file: source "sid:17603",
    # export None.
    #
    # 0 and 1 are what a remuxer writes when it has nothing real to say, so
    # they identify nothing and are not worth carrying - the same test
    # channel_key() applies.
    if service_id in (None, 0, 1):
        service_id = None

    if service_name:
        logger.debug("Source channel: %r (provider %r, service id %s).",
                     service_name, service_provider, service_id)
    elif service_id:
        logger.debug("Source names no channel; keeping its service id %s.",
                     service_id)
    elif ad_source:
        logger.info(
            "The source identifies no channel - neither a service name nor a "
            "service id - so the export cannot carry one."
        )

    # The service name counts as something to restore, and on its own.  This
    # guard used to ask only about audio dispositions and languages, so a
    # recording with a single unnamed audio track never reached the remux at
    # all - which would have fixed the two-track Channel 4 files and silently
    # missed every single-track SD one.
    have_audio_meta = any(t["dispositions"] or t["language"] for t in meta)
    if not have_audio_meta and not service_name and not service_id:
        return False        # nothing to restore - leave the file as smartcut wrote it

    tmp = path + ".meta.ts"
    # An audio track the broadcaster registered but did not transmit during
    # this section has no parameters, and ffmpeg will not open an output
    # containing it.  Drop those before they fail the remux; they hold nothing.
    dead = _unwritable_audio_streams(path)
    if dead:
        logger.info(
            "Dropping %d empty audio track(s) from the .ts: the broadcaster "
            "registered them but transmitted nothing in the kept section.",
            len(dead),
        )
    # Read deep, as _unwritable_audio_streams() just did.  Opened with the
    # default probe, a receiver-mix AD track that the deep probe reads as
    # 48 kHz stereo has no sample rate, and ffmpeg refuses to write it:
    # "Error opening output files: Invalid argument", rc=234 - the failure
    # item 1k had been watching for, reproduced on a BBC Three HD recording's
    # opening minutes (2026-10-04).  The two checks disagreed, so the track
    # was neither dropped as empty nor written.
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        *DEEP_PROBE, "-i", path,
        "-map", "0", "-map", "-0:d", "-ignore_unknown",
    ]
    for a in dead:
        cmd += ["-map", "-0:a:%d" % a]
    # -copyts: keep every timestamp exactly as the cut wrote it.  Without it,
    # ffmpeg normalises timestamps, and a SPARSE audio-description track -
    # sent only while the narrator speaks, with gaps of a minute and more -
    # whose format it cannot identify had its packets laid end to end: a
    # 5USA recording's narration ran 647 s early by the end of a 15-minute
    # scene and then fell silent (2026-10-04).  The other streams are
    # untouched by it: exports with continuous audio came out identical,
    # timestamps included.
    cmd += ["-c", "copy", "-copyts"]
    cmd += _ffmpeg_audio_meta_args(ad_source, skip=dead, sources=audio_sources)
    if service_name:
        cmd += ["-metadata", "service_name=%s" % service_name]
    if service_provider:
        cmd += ["-metadata", "service_provider=%s" % service_provider]
    if service_id:
        cmd += ["-mpegts_service_id", str(service_id)]
    cmd += [
        "-max_interleave_delta", "60000000",   # 60s window (microseconds)
        "-muxpreload", "0", "-muxdelay", "0",
        tmp,
    ]
    if progress_cb is not None:
        progress_cb({"percent": -1, "phase": "finalise"})
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not os.path.exists(tmp) or \
            os.path.getsize(tmp) == 0:
        # Log SEVERAL lines of ffmpeg's output, not just the last one.
        #
        # ffmpeg's final line is usually the generic summary - "Error opening
        # output files: Invalid argument" - while the line that says WHICH
        # argument sits above it.  Logging only the last one produced exactly
        # that: a real failure on one scene of a three-scene join, rc=234,
        # and nothing to act on.  Five lines is enough for the cause and
        # short enough not to bury the log.
        tail = [ln for ln in (res.stderr or "").strip().splitlines() if ln.strip()]
        logger.warning(
            "Audio-metadata finalise failed (rc=%s); keeping the file as cut.",
            res.returncode,
        )
        for ln in (tail[-5:] if tail else ["(no output from ffmpeg)"]):
            logger.warning("  ffmpeg: %s", ln)
        _safe_remove(tmp)
        return False
    os.replace(tmp, path)
    restored = []
    if have_audio_meta:
        restored.append("audio dispositions/language")
    if service_name:
        restored.append("service name %r" % service_name)
    if service_id:
        restored.append("service id %s" % service_id)
    logger.info("Restored source %s on the .ts.", " and ".join(restored))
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
    "source" leaves it untouched).  Applied losslessly to the cut's video
    bitstream before any mux - the pixels are never re-encoded, only the aspect
    signalling changes - so a 16:9-flagged 4:3 recording can be set right.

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
    aspect_source = None        # temp aspect-corrected source for .ts/.mp4
    cover_source = source_path  # the real file, whatever is cut below
    # The programme's title and description, for an .mkv or .mp4.  A joiner
    # scene piece is skipped: it is an intermediate, and its scenes may come
    # from different programmes.
    programme = None
    if (want_mkv or want_mp4) and not summary_compact:
        programme = _programme_details_for(source_path, keep_ranges,
                                           frame_index)
    try:
        # A 4:3/16:9 override can't be stamped onto the finished cut for .ts/.mp4
        # - smartcut's output has an SPS at every seam and the bitstream filter
        # truncates it at the first.  So stamp the aspect onto the (single-SPS)
        # source up front and cut that; the cut then inherits it on both copied
        # and re-encoded frames.  .mkv sets the aspect on the container at mux
        # time, so it's left untouched here.  The frame index still matches (the
        # rewrite preserves timing), and a rewrite that drops frames is rejected
        # inside the helper, so this can never shorten the export.
        if not want_mkv and aspect not in (None, "", "source"):
            aspect_source = _aspect_correct_source(
                source_path, aspect, cancel_cb=cancel_cb,
                work_dir=os.path.dirname(out_path) if final_path else None,
            )
            if aspect_source:
                source_path = aspect_source

        audio_drop_reason = {}
        audio_written = _run_smartcut(
            source_path, cut_target, segments, n_audio, keep_ranges, fps,
            progress_cb=progress_cb, cancel_cb=cancel_cb,
            source_interlaced=getattr(frame_index, "interlaced", None),
            # Hand over the container built above rather than have it walk the
            # whole file a second time.
            media_container=source,
            drop_reason=audio_drop_reason,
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

        # The display aspect, if any, was stamped onto the source before the cut
        # for .ts/.mp4; .mkv sets it on the container in the mux below.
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
        _safe_remove(aspect_source)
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


def probe_subtitle_tracks(path):
    """The subtitle tracks a finished file carries, as (codec, language)
    pairs - [] for none - or None when the file cannot be read.

    Probed ONCE, when an export or a join completes, and stored in its stats,
    so the log's summary and the completion window report the same finding.
    None is kept distinct from [] on purpose: "no subtitles" is a finding,
    and a file that could not be read must not be reported as one.
    """
    if not path or not os.path.isfile(path):
        return None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=codec_name:stream_tags=language",
             "-of", "json", path],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return [(s.get("codec_name", ""), (s.get("tags") or {}).get("language", ""))
            for s in data.get("streams", [])]


def describe_subtitle_tracks(tracks, name_of=None):
    """One line for a list of (codec, language) pairs: "DVB subtitles (eng)",
    several joined with commas, or "None".

    `name_of(codec)` gives a track's display name; the default is the plain
    English one, for the log.  The completion window passes a translating
    one, so both use the same wording from utils.program_info.
    """
    from utils.program_info import _SUBTITLE_TYPES
    if name_of is None:
        name_of = lambda codec: _SUBTITLE_TYPES.get(codec) or (codec or "?").upper()
    if not tracks:
        return "None"
    return ", ".join("%s (%s)" % (name_of(c), lang) if lang else name_of(c)
                     for c, lang in tracks)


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
