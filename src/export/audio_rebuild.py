"""Putting a cut's sound right after the lossless cut.

Three ways, from lightest to heaviest: repackaging a .ts whose audio players
cannot read (mkvmerge), re-encoding only the few frames whose channel
configuration differs from the rest (see audio_repair.py), and building the
sound again from the source recording, grafted under the cut video, when the
copied audio cannot be trusted.  The checks that the sound lines up with the
picture afterwards are here too.

Moved out of exporter.py, unchanged, in 2.20.17.  It imports only running.py,
mkvmerge.py and audio_checks.py from this package, so exporter.py can import
it.
"""

import logging
import os
import subprocess

from PySide6.QtCore import QT_TRANSLATE_NOOP

from utils.note_text import NoteText
from utils.proc import popen_progress, read_stderr, run_quick
from export.audio_checks import _audio_codecs, _has_audio, _usable_audio_tracks
from export.mkvmerge import MKVMERGE_PROBE
from export.running import (
    _Cancelled,
    _container_seconds,
    _run_cancellable,
    _safe_remove,
    DEEP_PROBE,
    ExportError,
)
from export.sub_flags import subtitle_flags

logger = logging.getLogger(__name__)

# The save summary's note when _repair_audio_configs() patched some frames.
_NOTE_AUDIO_PATCHED = QT_TRANSLATE_NOOP("ExportNotes", "a few audio frames were re-encoded")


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


def _audio_codec_names(path):
    """[(stream index, codec name)] for the audio streams in `path`."""
    out = []
    try:
        text = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index,codec_name",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, errors="replace",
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
            capture_output=True, text=True, errors="replace",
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
            capture_output=True, text=True, errors="replace",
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

        res = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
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
