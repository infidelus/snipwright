"""Finishing a saved .ts: padding a cut too small for tools to recognise,
dropping audio tracks that carry nothing, and restoring what the cut loses -
the audio description flags, languages and the channel's service name.

Moved out of exporter.py, unchanged, in 2.20.19.  It imports only running.py
and audio_checks.py from this package, so exporter.py can import it.
"""

import logging
import os
import subprocess

from utils.proc import run_quick
from repair.stream_fix import _source_service
from repair.chalkline import _GENERIC_SERVICE
from export.audio_checks import _ffmpeg_audio_meta_args, _source_audio_meta
from export.running import _run_cancellable, _safe_remove, DEEP_PROBE

logger = logging.getLogger(__name__)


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
            capture_output=True, text=True, errors="replace",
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
    res = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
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
