"""Chapters, and the .mkv files that carry them.

Where the chapters fall in the output, and writing the .mkv from the finished
cut with mkvmerge, or with ffmpeg when mkvmerge is absent or cannot do it.
"""

import json
import logging
import os
import subprocess

from PySide6.QtCore import QT_TRANSLATE_NOOP

from export.sub_flags import subtitle_flags
from utils.note_text import NoteText
from utils.proc import run_quick
from export.audio_checks import (
    _audio_census_ok,
    _audio_frame_count,
    _dominant_audio_profile,
    _ffmpeg_audio_meta_args,
    _mkv_audio_ok,
    _source_audio_meta,
)
from export.mkvmerge import (
    _mkvmerge_exe,
    _mkvmerge_missing_audio,
    _mkvmerge_sees_video,
    _mkvmerge_subtitle_track_ids,
    _mkvmerge_video_track_id,
    MKVMERGE_PROBE,
)
from export.running import (
    _aspect_dar,
    _Cancelled,
    _is_matroska,
    _run_cancellable,
    _run_ffmpeg_with_progress,
    DEEP_PROBE,
    ExportError,
)

logger = logging.getLogger(__name__)


def _jump_between(clock_jumps, t0, t1):
    """Total clock jump, in seconds, lying strictly between t0 and t1."""
    return sum(amount for split, amount in clock_jumps if t0 < split < t1)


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
                 audio_mka], capture_output=True, text=True, errors="replace")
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
                    [exe, *MKVMERGE_PROBE, "-J", ts_path], capture_output=True, text=True, errors="replace",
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
                    [exe, "--help"], capture_output=True, text=True, errors="replace",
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


_NOTE_MKV_NO_AUDIO = QT_TRANSLATE_NOOP("ExportNotes", "audio missing from the MKV")

_NOTE_MKV_AUDIO_UNPLAYABLE = QT_TRANSLATE_NOOP("ExportNotes", "the MKV's audio may not play")
