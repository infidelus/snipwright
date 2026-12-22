"""Subtitles in a save: which kinds a container can hold, the text subtitles
carried into an .mkv or .mp4, the teletext note, and the list of subtitle
tracks the message after a save shows.

DVB and disc subtitles redrawn for a join are in dvb_subtitles.py, the cue
handling for text subtitles in text_subs.py, and the track flags in
sub_flags.py.

Moved out of exporter.py, unchanged, in 2.20.18.  It imports only running.py
and mkvmerge.py from this package, so exporter.py can import it.
"""

import json
import logging
import os
import subprocess

from PySide6.QtCore import QT_TRANSLATE_NOOP

from utils.note_text import counted
from utils.proc import run_quick
from export.mkvmerge import _mkvmerge_exe
from export.running import _Cancelled, _run_cancellable, _safe_remove

logger = logging.getLogger(__name__)


# Subtitle codecs a transport stream can carry.  Everything else - a rip's
# PGS, SubRip or ASS - has nowhere to live in a .ts.
TS_SUBTITLE_CODECS = ("dvb_subtitle", "dvb_teletext")


# The save summary's subtitle notes, marked for translation like exporter.py's
# other headlines (see utils/note_text.py): (one, many) pairs.
_NOTE_SUBS_LOST = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle track not carried over"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle tracks not carried over"),
)
_NOTE_SUBS_UNCOPYABLE = (
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle track could not be copied"),
    QT_TRANSLATE_NOOP("ExportNotes", "%d subtitle tracks could not be copied"),
)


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
            capture_output=True, text=True, errors="replace", timeout=60,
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
            capture_output=True, text=True, errors="replace").stdout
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
            capture_output=True, text=True, errors="replace", timeout=30,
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
