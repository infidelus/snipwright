"""Did every kept frame reach the cut, and does it play?

Counting pictures cannot answer that.  On field-coded HD one frame is one or
two pictures, unpredictably, and a frame can be in the file yet refuse to
decode because the frame it was built from was cut away - most of the loss
fixed in 2.20.12 was of that kind, and the summary said nothing.

So each kept frame is looked for by its TIME.  The whole cut is listed, which
is quick, but only the stretch around each cut is decoded, that being where
cutting can do harm.  A frame counts as lost only when the source can play
it: a damaged recording has frames nothing can show, and those are not
Snipwright's doing.

Nothing here can fail a save: if the check cannot be made, it says so in the
log and reports nothing.
"""
import bisect
import logging
import time

import av

from smartcut.open_options import LEGACY_OPEN_ARGS

logger = logging.getLogger(__name__)

# How near a decoded frame must be to its picture, in frames.  They carry
# the same time, so this only allows for rounding.
_NEAR = 0.4
# Groups of pictures decoded each side of a cut, and the most seconds of them.
_GROUPS = 4
_MOST_SECONDS = 15.0
# A leap between neighbouring frames longer than this is the source's clock
# jumping, which the cutter closes up (smart_cut.find_clock_jumps).
_CLOCK_JUMP = 60.0
# Of one run of lost frames, how many are looked for in the source.
_SOURCE_SAMPLE = 200
# How far from half a frame behind the picture before a second field may
# be, in frames.  Fields are stamped exactly half a frame apart; .mkv's
# milliseconds move that by a hundredth or so.
_FIELD_SLACK = 0.05
# How far a gap may be from making up a misplaced picture exactly, in
# frames.
_GAP_SLACK = 0.15
# How far after a close picture a gap may come to show it was misplaced,
# not a second field, in seconds.
_GAP_LOOK = 3.0
# A stretch taking longer than this to reach and decode, in seconds.
_SLOW_SEEK = 1.0


class _Cancelled(Exception):
    pass


def _near(times, t, tolerance):
    """Index of the entry of sorted `times` nearest t, or None if not near."""
    i = bisect.bisect_left(times, t)
    best = min((j for j in (i - 1, i) if 0 <= j < len(times)),
               key=lambda j: abs(times[j] - t), default=None)
    return best if best is not None and abs(times[best] - t) <= tolerance \
        else None


def _open(path):
    # Not the deep probe used for cutting: that is for finding every audio
    # track, and only the video matters here.
    return av.open(str(path), **LEGACY_OPEN_ARGS)


def _picture_times(path, cancelled):
    """Sorted times of every picture, and of the keyframes, in seconds."""
    times, keys = [], []
    with _open(path) as box:
        stream = box.streams.video[0]
        for n, p in enumerate(box.demux(stream)):
            if n % 2000 == 0:
                cancelled()
            if p.pts is None:
                continue
            t = float(p.pts * p.time_base)
            times.append(t)
            if p.is_keyframe:
                keys.append(t)
    return sorted(times), sorted(keys)


def _played(path, first_key, end, cancelled):
    """Sorted times of the frames that decode from the keyframe at
    `first_key` up to `end`."""
    for back in (1.0, 6.0, None):
        shown, begun = [], False
        with _open(path) as box:
            stream = box.streams.video[0]
            stream.thread_type = "AUTO"
            if back is not None:
                at = max(first_key - back, 0.0)
                try:
                    box.seek(int(at / stream.time_base), stream=stream,
                             backward=True)
                except Exception:
                    continue

            def take(packet):
                try:
                    frames = stream.codec_context.decode(packet)
                except av.error.FFmpegError:
                    return
                shown.extend(float(f.pts * f.time_base) for f in frames
                             if f.pts is not None)

            late = False
            for n, p in enumerate(box.demux(stream)):
                if n % 50 == 0:
                    cancelled()
                if p.pts is None:
                    continue
                t = float(p.pts * p.time_base)
                if not begun:
                    if not p.is_keyframe or t < first_key - 0.001:
                        continue
                    # The seek landed beyond it: go back further.
                    late = t > first_key + 0.001
                    if late:
                        break
                    begun = True
                take(p)
                # Decode order runs ahead of display order, never by a second.
                if t > end + 1.0:
                    break
            if late or not begun:
                continue
            take(None)
        return sorted(shown)
    return None


def _played_each(path, spans, cancelled):
    """What `_played` gives for each (first keyframe, count from, end).

    Normally by seeking to each.  A cut still holding an audio track with
    nothing in it took over two seconds for every seek - Film4, 2.20.13 -
    where reading the whole file took one, so after a slow one the rest are
    done in a single pass."""
    results = []
    for key, _count, end in spans:
        begun = time.perf_counter()
        results.append(_played(path, key, end, cancelled))
        if time.perf_counter() - begun > _SLOW_SEEK and \
                len(results) < len(spans):
            return results + _in_one_pass(path, spans[len(results):],
                                          cancelled)
    return results


def _in_one_pass(path, spans, cancelled):
    results = []
    with _open(path) as box:
        stream = box.streams.video[0]
        stream.thread_type = "AUTO"
        decoder = stream.codec_context
        shown, begun = [], False

        def take(packet):
            try:
                frames = decoder.decode(packet)
            except av.error.FFmpegError:
                return
            shown.extend(float(f.pts * f.time_base) for f in frames
                         if f.pts is not None)

        for n, p in enumerate(box.demux(stream)):
            if n % 500 == 0:
                cancelled()
            if p.pts is None:
                continue
            t = float(p.pts * p.time_base)
            if begun and t > spans[len(results)][2] + 1.0:
                take(None)
                decoder.flush_buffers()
                results.append(sorted(shown))
                shown, begun = [], False
                if len(results) == len(spans):
                    return results
            if not begun:
                if not p.is_keyframe or \
                        t < spans[len(results)][0] - 0.001:
                    continue
                begun = True
            take(p)
        if begun:
            take(None)
            results.append(sorted(shown))
    return results + [None] * (len(spans) - len(results))


def _frame_times(times, frame):
    """The cut's pictures as frames: the second field of a pair is dropped.

    Always, however few pairs there are.  This used to be done only when the
    cut held 2% more pictures than frames, but BBC One HD sends a programme
    as whole frames and some of its closing credits as field pairs - 59
    frames in 48,075 - so the second fields were taken for frames of their
    own, found not to play 0.02s after the real ones, and reported as six
    missing frames that were all there (2026-12-23).  Pictures of
    progressive video are a whole frame apart, so nothing else is touched.

    But a picture close behind another is not always a second field.  At a
    join the cutter can time the opening second or so of a section a frame
    early, so its first picture lands on the last one of the section before
    and a frame's gap follows when the timing comes right again.  On a
    Legend recording that was taken for three field pairs at three joins,
    and reported as three missing frames that were all there (2026-12-24).
    So a close picture is kept when a gap that makes up for it comes after
    it within _GAP_LOOK seconds, after at least one whole frame and before any
    other close picture, each gap answering for one picture only.  Field
    pairs carry no such gap - two fields take one frame's time - and
    field-coded video has another pair a frame later, so a frame really
    lost there is not explained away.

    A cut ending part-way through a group of pictures can be timed early in
    the same way, and there no gap follows: the early timing runs to the
    end.  On other Legend recordings the last frames of a cut sat a quarter,
    and four tenths, of a frame behind the one before.  A second field is half a frame
    behind its first, so a picture much nearer or further than that is not
    one, gap or none.

    And a section can open exactly half a frame behind the last picture of
    the one before.  On an ITV1 HD recording the cutter timed two sections
    half a frame early, each after a section whose end was field-coded and
    re-encoded, so their opening keyframes sat where a second field would,
    were dropped, and were reported as two missing frames that were all
    there (2026-12-26).  What tells them apart is the picture after.  The
    frame after a field pair comes a whole number of frames after the pair's
    FIRST field; after a section that slipped by half a frame, the pictures
    run on whole frames from the keyframe instead, and at the end of a run of
    field pairs in such a section the same is true of its last picture.  So
    a picture half a frame behind is kept when the next picture is a whole
    number of frames after it.  A real second field can never pass that,
    the next picture being a whole number of frames after its FIRST field
    even when frames between were lost, so those losses are still counted.
    """
    close = [i for i in range(1, len(times))
             if times[i] - times[i - 1] < 0.6 * frame]
    # Pictures too near or too far behind the one before to be its second
    # field.
    off_field = {i for i in close
                 if abs(times[i] - times[i - 1] - 0.5 * frame)
                 > _FIELD_SLACK * frame}

    def whole(span):
        n = span / frame
        return n > 0.5 and abs(n - round(n)) <= _FIELD_SLACK

    # Pictures half a frame behind that the next picture follows by whole
    # frames.
    off_field.update(i for i in close
                     if i + 1 < len(times)
                     and whole(times[i + 1] - times[i])
                     and not whole(times[i + 1] - times[i - 1]))
    gaps = [i for i in range(1, len(times))
            if times[i] - times[i - 1] > (1 + _GAP_SLACK) * frame]
    kept_close, used = set(), set()
    for n, i in enumerate(close):
        # The gap makes up what the close picture took: a picture c of a
        # frame behind the one before leaves a gap of 2 - c frames.  It
        # must not follow at once: a lost frame of field-coded video
        # leaves a second field right before a gap.
        want = (2 - _GAP_SLACK) * frame - (times[i] - times[i - 1])
        limit = close[n + 1] if n + 1 < len(close) else len(times)
        for g in gaps[bisect.bisect_right(gaps, i + 1):]:
            if g > limit or times[g] - times[i] > _GAP_LOOK:
                break
            if g not in used and times[g] - times[g - 1] >= want:
                kept_close.add(i)
                used.add(g)
                break
    out = []
    for i, t in enumerate(times):
        if out and t - out[-1] < 0.6 * frame and i not in kept_close \
                and i not in off_field:
            continue
        out.append(t)
    return out


def _windows(starts, end, keys):
    """[(keyframe to decode from, count from, count to)] around each cut."""
    spans = []
    for t in starts + [end]:
        i = bisect.bisect_right(keys, t + 0.001) - 1
        lo = max(0, i - _GROUPS)
        while lo < i - 1 and t - keys[lo] > _MOST_SECONDS:
            lo += 1
        hi = i + _GROUPS
        stop = keys[hi] if 0 <= hi < len(keys) else end + 1.0
        stop = min(stop, t + _MOST_SECONDS)
        # The first group only gets the decoder going: its opening frames
        # may lean on the group before.  At the very start there is none.
        count = keys[lo] if lo == 0 else keys[min(lo + 1, len(keys) - 1)]
        if spans and keys[lo] <= spans[-1][2]:
            spans[-1][2] = max(spans[-1][2], stop)
        else:
            spans.append([keys[lo], count, stop])
    return spans


def _source_plays(source_path, index, frames, frame, cancelled):
    """How many of the source's `frames` (one unbroken run) the source plays."""
    tick = index.time_base[0] / index.time_base[1]
    sample = frames[:_SOURCE_SAMPLE]
    first = int(index.pts[sample[0]])
    keys = index.keyframe_pts
    i = max(0, bisect.bisect_right(keys, first) - 3)
    shown = _played(source_path, int(keys[i]) * tick,
                    int(index.pts[sample[-1]]) * tick, cancelled)
    if shown is None:
        return 0
    good = sum(_near(shown, int(index.pts[f]) * tick, _NEAR * frame)
               is not None for f in sample)
    return round(good * len(frames) / len(sample))


def _without_unplayable_leading(cut_path, times, keys, fps, cancelled):
    """The cut's picture times less any before its first keyframe that
    cannot play.

    A cut that begins at a recording's first frame can carry the pictures
    that follow that keyframe in the file but come before it on screen, and
    lean on a frame from before the recording began.  Nothing can show them,
    so they are not frames.  Counted as pictures, they stood in for frames
    really missing: a test with an older, frame-losing cutter put back lost
    the last 7 frames of such a cut while it held 7 of these, the count came
    out even, and the check - which decodes only from keyframes onwards -
    reported nothing (2026-12-23).  Pictures there that do play (HEVC's
    decodable leading pictures) stay counted.
    """
    leading = [t for t in times if t < keys[0] - 0.001]
    if not leading:
        return times
    shown = _played(cut_path, keys[0], keys[0], cancelled)
    if shown is None:
        return times
    dead = {t for t in leading
            if _near(shown, t, _NEAR / float(fps)) is None}
    if not dead:
        return times
    logger.info("Frame check: %d picture(s) before the cut's first keyframe "
                "cannot play, and are not counted.", len(dead))
    return [t for t in times if t not in dead]


def _without_unplayable_start(source_path, index, keep_ranges, frame,
                              cancelled):
    """`keep_ranges` less any opening frames the source cannot play.

    A recording begins part-way through a group of pictures, so its first
    frames - up to a second or so - lean on ones never recorded and are not in
    the cut.  Everything is placed from the first frame, so counting them in
    would put every later one out."""
    (a, b), rest = keep_ranges[0], list(keep_ranges[1:])
    keys = index.keyframe_pts
    tick = index.time_base[0] / index.time_base[1]
    if int(index.pts[a]) >= int(keys[min(2, len(keys) - 1)]):
        return keep_ranges
    last = min(b, index.frame_count - 1)
    look = min(last, a + _SOURCE_SAMPLE)
    shown = _played(source_path, int(keys[0]) * tick,
                    int(index.pts[look]) * tick, cancelled)
    if shown:
        for f in range(a, look + 1):
            if _near(shown, int(index.pts[f]) * tick, _NEAR * frame) \
                    is not None:
                return [(f, b)] + rest
    return keep_ranges


def lost_frames(cut_path, source_path, index, keep_ranges, fps,
                cancel_cb=None):
    """(how many kept frames are lost, [seconds into the cut of each place]).

    (0, []) when none are, when the check cannot be made, or on a cancel -
    which the save notices for itself.

    Frames are matched to source frames by ORDER, not by time.  2.20.13 went
    by time, and the cutter places pictures up to a frame out around a join
    (0.44 at the start of a section on Legend and other SD channels, a 1.94
    step and a 0.06 one later), so it reported frames that were all there."""
    def cancelled():
        if cancel_cb is not None and cancel_cb():
            raise _Cancelled

    try:
        frame = 1.0 / float(fps)
        times, keys = _picture_times(cut_path, cancelled)
        if not times or not keys or not keep_ranges:
            return 0, []
        times = _without_unplayable_leading(cut_path, times, keys, fps,
                                            cancelled)
        keep_ranges = _without_unplayable_start(
            source_path, index, keep_ranges, frame, cancelled)
        kept = [f for a, b in keep_ranges
                for f in range(a, min(b, index.frame_count - 1) + 1)]
        shown_at = _frame_times(times, frame)
        total, places = 0, []

        # Pictures not in the cut at all.  A count says how many; where is
        # not known, so the length check's figure stands in for the place.
        short = len(kept) - len(shown_at)
        if short > 0:
            total += short
            logger.info("Frame check: the cut holds %d picture(s) fewer than "
                        "the %d frames kept.", short, len(kept))

        # Where each kept section starts in the cut, counted in frames.
        starts, n = [], 0
        for a, b in keep_ranges:
            starts.append(min(n, len(shown_at) - 1))
            n += min(b, index.frame_count - 1) - a + 1

        lost = set()
        spans = _windows([shown_at[i] for i in starts], times[-1], keys)
        for (key, count, stop), shown in zip(
                spans, _played_each(cut_path, spans, cancelled)):
            if shown is None:
                logger.info("Frame check: could not read the cut at %.1fs.",
                            key - times[0])
                continue
            lost.update(
                i for i in range(bisect.bisect_left(shown_at, count - 0.001),
                                 bisect.bisect_left(shown_at, stop))
                if _near(shown, shown_at[i], _NEAR * frame) is None)

        # Runs of frames that do not play, each checked against the source.
        # With pictures missing as well, the order is out by that many, and
        # the source is looked at near enough.
        run = []
        for i in sorted(lost) + [None]:
            if run and (i is None or i != run[-1] + 1):
                frames = [kept[min(j, len(kept) - 1)] for j in run]
                n = _source_plays(source_path, index, frames, frame,
                                  cancelled)
                if n:
                    total += n
                    places.append(shown_at[run[0]] - times[0])
                else:
                    logger.info(
                        "Frame check: %d frame(s) at %.1fs do not play in the "
                        "source either.", len(run), shown_at[run[0]] - times[0])
                run = []
            if i is not None:
                run.append(i)
        if short > 0 and not places:
            places.append(None)
        return total, places
    except _Cancelled:
        return 0, []
    except Exception:
        logger.warning("Frame check: could not be made.", exc_info=True)
        return 0, []
