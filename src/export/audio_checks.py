"""Reading a file's audio tracks: their labels, their frame counts, and
whether they decode."""

import json
import logging
import os

from utils.proc import popen_progress, read_stderr, run_quick
from export.running import _Cancelled, _container_seconds, _run_cancellable

logger = logging.getLogger(__name__)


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
            capture_output=True, text=True, errors="replace",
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


def _audio_codecs(path):
    """``codec_name`` for each audio stream, in order, de-duplicated by index
    (an MPEG-TS file can list a stream once per program)."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index,codec_name",
             "-of", "default=noprint_wrappers=1", path],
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
    seen = set()
    codecs = []
    for rec in records:
        idx = rec.get("index")
        if idx in seen:
            continue
        seen.add(idx)
        codecs.append(rec.get("codec_name", ""))
    return codecs


def _has_audio(path):
    """True if the file has at least one audio stream (used to confirm a rebuild
    actually produced audio)."""
    return len(_audio_codecs(path)) > 0
