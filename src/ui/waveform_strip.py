"""The sound waveform under the thumbnail strip.

VideoReDo drew one under its thumbnails, and this follows it: beneath each
thumbnail is that frame's own stretch of sound (with a thumbnail interval
set, the sound from it to the next thumbnail), so the frame where a voice
starts, or the short silence at the edge of an advert break, can be found
by eye while stepping.  It belongs to the thumbnail strip - it covers the
frames the thumbnails show, hides when they are hidden, and a click on it
goes to the frame above, as a click on the thumbnail does.

The levels are worked out once per recording, in the background, by ffmpeg
reading the first audio track: decoded to mono at 8 kHz and reduced to the
loudest sample in each millisecond, stored as whole decibels.  A 43-minute
Channel 4 HD recording took about four seconds on a busy machine.  They are
cached like the frame index, so a file opened again shows its waveform at
once.  Until they arrive the strip is simply empty; nothing waits for them.

Lining sound up with picture is the part that matters, because a waveform a
frame out is worse than none.  ffmpeg is run with -copyts, so the audio keeps
the recording's own clock - the one the frame index is built from - and
hands it back in one-second packets that each carry their timestamp, so
every second is placed by its own time (see compute_levels()).  Sound
before the first picture is dropped, a gap is filled with silence, and
ffmpeg's usual smoothing of a broadcast clock jump is not applied, so a
frame's levels sit at the same time on both clocks even after a jump.
"""

import hashlib
import logging
import os
import subprocess
import time
from pathlib import Path

import numpy as np

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QWidget

log = logging.getLogger("snipwright")


# One value per millisecond.  A frame (40 ms at 25 fps) is spread across a
# whole thumbnail's width, so it needs this much detail to read as a
# waveform rather than a few blocks.
LEVELS_PER_SECOND = 1000

# ffmpeg's output rate.  Eight samples per millisecond is plenty to find
# each millisecond's peak, and keeps the pipe small: a three-hour recording
# streams about 170 MB through it, a second at a time.
_DECODE_RATE = 8000

# The quietest level drawn.  Anything below sits on the centre line, which
# is what makes a silence stand out.  Chalkline treats -45 dB as silence
# (SILENCE_DB), so -60 leaves room to see the fall into it.
FLOOR_DB = -60

STRIP_HEIGHT = 22

# Seconds added to every timestamp on the way through ffmpeg and taken off
# again here; see compute_levels().
_TIME_LIFT = 3600

# A day of sound.  Only a broadcast clock jump could push a timestamp past
# a real recording's length; this stops one asking for gigabytes.
_MAX_LEVELS = LEVELS_PER_SECOND * 86400

# Bump with any change to what compute_levels() produces, so levels worked
# out the old way are not loaded (see CLAUDE.md, "Caches will hide your fix").
CACHE_VERSION = 3

_BACKGROUND = QColor("#333339")              # the thumbnail strip's colour
_KEPT_TINT = QColor(47, 143, 60, 110)        # the scene bar's green, faint
_CUT_TINT = QColor(138, 42, 42, 90)          # the scene bar's red, faint
# View > Waveform Colour: the choices offered, light grey first (the
# default).  Each is bright enough to stand out on the dark strip and its
# green and red tints - VideoReDo's own pure blue does not, so its blue
# here is a lighter one.
COLOUR_CHOICES = (
    ("grey", "#b8c4d0"),
    ("blue", "#5a9bff"),
    ("green", "#6fdc6f"),
    ("yellow", "#ffe14d"),
    ("white", "#ffffff"),
)
DEFAULT_COLOUR = COLOUR_CHOICES[0][1]

# View > Waveform Scale.  Decibels shows quiet sound large, which is what
# makes a silence stand out; linear shows it small, so the rise and fall of
# speech shows on broadcast sound, which is kept loud nearly throughout.
SCALE_CHOICES = ("db", "linear")
_CENTRE = QColor(255, 255, 255, 40)
_CURSOR = QColor("#ffd400")


def valid_colour(value):
    """A colour setting as '#rrggbb', or the default if it is not one."""
    if isinstance(value, str):
        colour = QColor(value)
        if colour.isValid():
            return colour.name()
    return DEFAULT_COLOUR


def valid_scale(value):
    return value if value in SCALE_CHOICES else "db"


# ---------------------------------------------------------------------- #
# Cache
# ---------------------------------------------------------------------- #

def _cache_dir():
    from media.frame_index import CACHE_DIR
    # Beside the frame index's folder rather than inside it, so neither
    # cache's clearing or pruning can touch the other's files.
    return Path(CACHE_DIR).parent / "waveform"


def _cache_path(path):
    st = os.stat(path)
    key = hashlib.md5(
        f"{Path(path).resolve()}|{st.st_mtime_ns}|{st.st_size}"
        f"|v{CACHE_VERSION}".encode("utf-8")
    ).hexdigest()
    return _cache_dir() / f"{key}.npz"


def _load_cached(path):
    """(levels, origin seconds) from the cache, or None."""
    try:
        p = _cache_path(path)
        if not p.exists():
            return None
        with np.load(p, allow_pickle=False) as data:
            levels = data["levels"]
            origin = float(data["origin"])
        # Touched on use, so pruning by age only removes files not opened.
        os.utime(p, None)
        return levels, origin
    except Exception:
        return None


def _save_cached(path, levels, origin):
    try:
        p = _cache_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.stem + ".part.npz")
        np.savez(tmp, levels=levels, origin=np.float64(origin))
        os.replace(tmp, p)
    except Exception:
        log.debug("Could not cache the waveform for %s", path, exc_info=True)


def _cache_files(folder):
    # .npy from the first builds of this feature as well, so they are
    # cleared and aged out rather than left behind.
    return list(folder.glob("*.npz")) + list(folder.glob("*.npy"))


def _video_origin(path):
    """The first picture's time on the recording's own clock, in seconds.

    The frame index counts from the same instant (its start_pts is the
    video stream's start time - checked on channel4, itv1 and tptv3), but
    it is not built yet when the sound pass starts, so this reads it from
    the container directly.  Once the index arrives the strip checks the
    two agree and shifts the levels if they do not (see _align()).

    Returns (seconds, is_ts): whether it is a transport stream decides if
    it can be read in parts (see _parts_for).
    """
    import av
    try:
        with av.open(str(path)) as container:
            is_ts = "mpegts" in (container.format.name or "").split(",")
            for stream in container.streams.video:
                if stream.start_time is not None:
                    return float(stream.start_time * stream.time_base), is_ts
            if container.start_time is not None:
                return container.start_time / 1e6, is_ts
            return 0.0, is_ts
    except Exception:
        log.debug("Waveform: could not read the start time", exc_info=True)
    return 0.0, False


def prune_waveform_cache(max_age_days):
    """Remove cached waveforms not used within max_age_days (0 keeps all)."""
    try:
        if not max_age_days or max_age_days <= 0:
            return 0
        cutoff = time.time() - max_age_days * 86400
        removed = 0
        folder = _cache_dir()
        if folder.exists():
            for p in _cache_files(folder):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink()
                        removed += 1
                except OSError:
                    pass
        return removed
    except Exception:
        return 0


def clear_waveform_cache():
    """Delete every cached waveform now.  Returns (files, bytes)."""
    removed = freed = 0
    try:
        folder = _cache_dir()
        if folder.exists():
            for p in _cache_files(folder):
                try:
                    freed += p.stat().st_size
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
    except Exception:
        pass
    return removed, freed


# ---------------------------------------------------------------------- #
# Working out the levels
# ---------------------------------------------------------------------- #

# The sound pass reads a transport stream in this many parts at once
# (2.19.0).  It is limited by decoding, not by the disk: an hour of
# Freeview SD with MP2 sound took 15.3 s in one pass with his PC busy, and
# 7.8 / 4.2 / 3.3 s in 2 / 4 / 6 parts.  Four takes most of the gain
# without crowding out whatever else is running.
_MAX_PARTS = 4

# A part shorter than this is not worth a process of its own.
_MIN_PART_BYTES = 64 * 1024 * 1024

# Each part after the first starts this much earlier than its share, so it
# overlaps the part before.  The overlap must hold more than the second
# each part throws away at either end (see _read_part) plus the sound's
# lead over the picture in the multiplex (0.73 s on Channel 4 HD): 12 MB
# is about five seconds even at 20 Mbit/s.
_PART_OVERLAP = 12 * 1024 * 1024

# The MPEG clock wraps every 2^33 ticks of 90 kHz - 26.5 hours.  A part
# that starts after a wrap sees small timestamps again; one pass over the
# whole file has them unwrapped by ffmpeg.
_PTS_WRAP = (1 << 33) / 90000.0


def _ffmpeg_cmd(source):
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error",
        # The recording's own clock, the one the frame index uses.  Without
        # it ffmpeg counts from the file's start and smooths over a
        # broadcast clock jump, and the two clocks would disagree.
        "-copyts", "-i", source,
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        # async=1 fills a gap in the sound with silence, so each second's
        # packet is a continuous second and its timestamp holds throughout.
        # The asetpts lifts every time clear of zero: a NUT stream will not
        # carry a negative one, so the muxer quietly moved the whole track
        # later to avoid it.  An .mkv whose AAC starts 21 ms before zero
        # (the encoder's priming) came out 21 ms late until this was added.
        "-af", "aresample=%d:async=1:min_hard_comp=0.001,"
               "asetnsamples=n=%d:p=0,"
               "asetpts=PTS+%d/TB" % (_DECODE_RATE, _DECODE_RATE,
                                      _TIME_LIFT),
        "-ac", "1", "-c:a", "pcm_s16le", "-f", "nut", "-",
    ]


class _Levels:
    """The levels array the parts write into, shared between threads."""

    def __init__(self):
        import threading
        self.lock = threading.Lock()
        self.array = np.full(LEVELS_PER_SECOND * 3600, -127, dtype=np.int8)
        self.used = 0

    def put(self, at, db):
        if at < 0:                         # sound before the first picture
            db = db[-at:]
            at = 0
        if not len(db) or at > _MAX_LEVELS:
            return
        with self.lock:
            end = at + len(db)
            if end > len(self.array):
                grown = np.full(min(_MAX_LEVELS, max(end, 2 * len(self.array))),
                                -127, dtype=np.int8)
                grown[:len(self.array)] = self.array
                self.array = grown
                db = db[:len(self.array) - at]
                end = at + len(db)
            self.array[at:end] = db
            self.used = max(self.used, end)

    def snapshot(self):
        with self.lock:
            return self.array[:self.used].copy()


class _ReadOnly:
    """A pipe offering PyAV read() and nothing else.

    Given the pipe itself, PyAV sees its seek() and tries it.  On Linux the
    pipe answers "not seekable" and PyAV carries on; on Windows the same
    call raises OSError 22 and the open fails, so no waveform was ever
    drawn there (found over SSH on his Windows 10 VM, 2026-12-09).  With
    no seek() to find, PyAV reads the stream straight through on both.
    """

    def __init__(self, pipe):
        self._pipe = pipe

    def read(self, size=-1):
        return self._pipe.read(size)


def _read_part(source, first_seconds, levels, cancelled, on_start,
               drop_first=False, drop_last=False, unwrap=False):
    """Run ffmpeg over `source` and put what it reads into `levels`.

    Returns True if ffmpeg read to the end and finished cleanly.  A part
    other than the first throws away its first second (the decoder starting
    up mid-stream) and a part other than the last its final second (the
    packet cut off where the part ends); the neighbouring part's overlap
    supplies both.
    """
    import av

    try:
        proc = subprocess.Popen(_ffmpeg_cmd(source), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL)
    except OSError:
        log.debug("Waveform: ffmpeg could not be started", exc_info=True)
        return False
    if on_start is not None:
        on_start(proc)
    # Behind playback, exports and everything else on the machine: this is
    # a nicety and must never be what makes the editor stutter.
    try:
        os.setpriority(os.PRIO_PROCESS, proc.pid, 10)
    except (AttributeError, OSError):
        pass

    per = _DECODE_RATE // LEVELS_PER_SECOND
    container = None
    held = None                            # the last second, for drop_last
    first = True
    finished = False
    try:
        container = av.open(_ReadOnly(proc.stdout), format="nut", mode="r")
        stream = container.streams.audio[0]
        tb = float(stream.time_base)
        for packet in container.demux(stream):
            if cancelled():
                return False
            if packet.pts is None or not packet.size:
                continue
            if first:
                first = False
                if drop_first:
                    continue
            samples = np.frombuffer(bytes(packet), dtype="<i2")
            usable = len(samples) // per * per
            if not usable:
                continue
            peaks = np.abs(samples[:usable].astype(np.int32)).reshape(
                -1, per).max(1)
            with np.errstate(divide="ignore"):
                db = 20.0 * np.log10(np.maximum(peaks, 1) / 32768.0)
            db = np.clip(np.rint(db), -127, 0).astype(np.int8)
            seconds = packet.pts * tb - _TIME_LIFT
            if unwrap and seconds < first_seconds - 600:
                seconds += _PTS_WRAP
            at = int(round((seconds - first_seconds) * LEVELS_PER_SECOND))
            if drop_last:
                if held is not None:
                    levels.put(*held)
                held = (at, db)
            else:
                levels.put(at, db)
        finished = True
    except Exception:
        if not cancelled():
            log.debug("Waveform: reading ffmpeg's output failed",
                      exc_info=True)
        return False
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:
                pass
        if proc.poll() is None:
            proc.kill()
        try:
            proc.stdout.close()
        except Exception:
            pass
        proc.wait()
    return finished and proc.returncode == 0


def _parts_for(path, is_ts):
    """Byte ranges to read at once, or None to read the file in one pass.

    Only a transport stream can be cut at an arbitrary byte - it is a run
    of self-contained 188-byte packets, and ffmpeg finds the next one - so
    an .mkv or .mp4 is always read whole.
    """
    if not is_ts:
        return None
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    count = min(_MAX_PARTS, max(1, (os.cpu_count() or 2) // 2),
                size // _MIN_PART_BYTES)
    if count < 2:
        return None
    edges = [size * i // count for i in range(count + 1)]
    return [(max(0, edges[i] - (_PART_OVERLAP if i else 0)), edges[i + 1])
            for i in range(count)]


def _subfile(path, start, end):
    # ffmpeg's subfile protocol: everything after ",,:" is the path, commas
    # and colons included.
    return "subfile,,start,%d,end,%d,,:%s" % (start, end, path)


def compute_levels(path, first_seconds, cancelled=lambda: False,
                   on_start=None, on_progress=None, is_ts=False):
    """Peak level per millisecond of the first audio track, in whole dB.

    Element 0 is the instant `first_seconds` on the recording's own clock -
    the first frame's time - so element i is i ms after frame 0.  Returns
    an int8 array (-127 to 0), or None if there is no audio, ffmpeg fails,
    or `cancelled()` turns true.  `on_progress(levels_so_far)` is called
    about once a second with what has been read, so the strip can fill in
    while the rest is still being read.  `on_start(proc)` is called for
    every ffmpeg process started, so a caller can kill them all.

    ffmpeg decodes and does the arithmetic-heavy part; its output comes back
    in one-second packets inside a NUT stream, each carrying its own
    timestamp, and every packet is placed by that timestamp.  Raw PCM was
    tried first and is NOT safe: it carries no times, and the output began
    at the first decoded sound, which on a Channel 4 HD recording is 0.73 s
    before the first picture - the whole waveform came out 726 ms late.
    aresample's first_pts, which looked as though it would fix that, made
    no difference to the output there.

    Placing by timestamp is also what lets a transport stream be read in
    several parts at once (see _parts_for): each part's packets land where
    their own times say, whichever part finishes first.  If any part fails,
    the file is read again in one pass rather than shown with a hole.
    """
    import threading

    levels = _Levels()
    parts = _parts_for(path, is_ts)
    results = []

    def run(source, **kw):
        results.append(_read_part(source, first_seconds, levels, cancelled,
                                  on_start, **kw))

    threads = []
    if parts:
        last = len(parts) - 1
        for i, (start, end) in enumerate(parts):
            threads.append(threading.Thread(
                target=run, args=(_subfile(str(path), start, end),),
                kwargs=dict(drop_first=i > 0, drop_last=i < last,
                            unwrap=i > 0),
                daemon=True))
    else:
        threads.append(threading.Thread(target=run, args=(str(path),),
                                        daemon=True))
    for t in threads:
        t.start()
    reported = time.monotonic()
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(0.1)
        if (on_progress is not None and not cancelled()
                and time.monotonic() - reported >= 1.0):
            reported = time.monotonic()
            so_far = levels.snapshot()
            if len(so_far):
                on_progress(so_far)
    if cancelled():
        return None
    if parts and not all(results):
        log.info("Sound waveform: reading in %d parts failed, so it is "
                 "being read again in one pass.", len(parts))
        return compute_levels(path, first_seconds, cancelled, on_start,
                              on_progress, is_ts=False)
    if not all(results) and not levels.used:
        return None
    result = levels.snapshot()
    return result if len(result) else None


class _LevelsJob(QThread):
    """Works out one recording's levels off the UI thread."""

    ready = Signal(int, object, float)          # (token, levels, origin)
    partial = Signal(int, object, float)        # the same, so far

    def __init__(self, token, path, parent=None):
        super().__init__(parent)
        self.token = token
        self.path = path
        self._stop = False
        self._procs = []

    def cancel(self):
        self._stop = True
        for proc in list(self._procs):
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    def _started(self, proc):
        # Called from each part's thread; list.append is atomic.
        self._procs.append(proc)
        if self._stop:
            self.cancel()

    def run(self):
        began = time.monotonic()
        origin, is_ts = _video_origin(self.path)
        if self._stop:
            return
        levels = compute_levels(
            self.path, origin, cancelled=lambda: self._stop, is_ts=is_ts,
            on_start=self._started,
            on_progress=lambda so_far: self.partial.emit(
                self.token, so_far, origin))
        if self._stop:
            return
        if levels is None:
            log.info("Sound waveform: no audio could be read from this "
                     "recording, so none is shown.")
        else:
            log.info("Sound waveform worked out in %.1fs.",
                     time.monotonic() - began)
            _save_cached(self.path, levels, origin)
        self.ready.emit(self.token, levels, origin)


# ---------------------------------------------------------------------- #
# The strip
# ---------------------------------------------------------------------- #

class WaveformStrip(QWidget):
    """One frame of sound under each thumbnail of `bar`."""

    def __init__(self, bar):
        super().__init__(bar)
        self.bar = bar
        self.main = bar.main
        self.levels = None
        self._raw = None              # (levels, origin) before lining up
        self._index_origin = None
        self._path = None
        self._loud_db = -10.0
        self._token = 0
        self._job = None
        self._old_jobs = []
        self.setFixedHeight(STRIP_HEIGHT)
        self.setCursor(Qt.PointingHandCursor)
        settings = getattr(self.main, "config", {}).get("settings", {})
        self.colour = valid_colour(settings.get("waveform_colour"))
        self.scale = valid_scale(settings.get("waveform_scale"))

    def set_colour(self, colour):
        self.colour = valid_colour(colour)
        self.update()

    def set_scale(self, scale):
        self.scale = valid_scale(scale)
        self.update()

    # -- the recording ------------------------------------------------- #

    def begin(self, path):
        """A recording is opening: start on its sound straight away.

        Called before the frame index is built, so the sound pass runs
        alongside the indexing rather than after it - the first opening of
        a 45-minute recording was waiting another 10-15 seconds for the
        waveform once indexing had finished (found in testing).  The
        levels are shown once attach() has the index to line them up with.
        """
        self.reset()
        self._path = path
        if not path:
            return
        cached = _load_cached(path)
        if cached is not None:
            self._raw = cached
            self._align()
            return
        self._token += 1
        job = _LevelsJob(self._token, path)
        job.ready.connect(self._on_ready)
        job.partial.connect(self._on_ready)
        job.finished.connect(lambda j=job: self._forget(j))
        self._job = job
        job.start()

    def attach(self, path, index):
        """The recording's frame index is ready: show the levels with it."""
        if path != self._path:
            # Opened by a route that did not call begin() first.
            self.begin(path)
        self._index_origin = None
        if index is not None and index.frame_count:
            num, den = index.time_base
            self._index_origin = index.start_pts * num / den
        self._align()

    def _align(self):
        """Show the levels once both they and the index are here.

        Element 0 of the levels is the time the sound pass read from the
        container; the frame index counts from its own start_pts.  They
        agree on every recording checked, but if one ever did not, the
        levels are shifted to the index's clock rather than drawn out of
        step.
        """
        if self._raw is None or self._index_origin is None:
            return
        levels, origin = self._raw
        shift = int(round((self._index_origin - origin) * LEVELS_PER_SECOND))
        if shift:
            log.info("Sound waveform: shifted %d ms to the frame index's "
                     "start.", shift)
            if shift > 0:
                levels = levels[shift:]
            else:
                levels = np.concatenate(
                    [np.full(-shift, -127, dtype=np.int8), levels])
        self._set_levels(levels)

    def reset(self):
        """The recording has closed or another is opening."""
        self._token += 1
        self.levels = None
        self._raw = None
        self._index_origin = None
        self._path = None
        job, self._job = self._job, None
        if job is not None and job.isRunning():
            job.cancel()
            # Kept until it has actually finished: a QThread destroyed while
            # running takes the whole application down with it.
            self._old_jobs.append(job)
        self.update()

    def shutdown(self, wait_ms=3000):
        """Stop any job before the application exits."""
        self.reset()
        for job in list(self._old_jobs):
            job.wait(wait_ms)

    def _forget(self, job):
        if job in self._old_jobs:
            self._old_jobs.remove(job)
        if job is self._job:
            self._job = None

    def _set_levels(self, levels):
        self.levels = levels
        # The linear scale's full height: this recording's loud level - the
        # 99.9th percentile of its peaks, so one stray click does not set
        # it.  Measured against full scale instead, ordinary broadcast
        # speech (peaks around -30 dB at this rate) drew one pixel high.
        self._loud_db = -10.0
        if levels is not None and len(levels):
            sample = levels[::10] if len(levels) > 100000 else levels
            self._loud_db = float(min(-1.0, np.percentile(sample, 99.9)))
        self.update()

    def _on_ready(self, token, levels, origin):
        if token != self._token:
            return                  # a recording since closed
        if levels is None:
            return
        self._raw = (levels, origin)
        self._align()

    # -- input ---------------------------------------------------------- #

    def _label_at(self, x):
        for label in self.bar._labels:
            g = label.geometry()
            if g.left() <= x <= g.right() and label.frame_index >= 0:
                return label
        return None

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.LeftButton
                and self.rect().contains(event.position().toPoint())):
            label = self._label_at(int(event.position().x()))
            if label is not None:
                self.bar._on_thumb_clicked(label.frame_index)
        super().mouseReleaseEvent(event)

    # -- drawing -------------------------------------------------------- #

    def paintEvent(self, event):
        painter = QPainter(self)
        w, h = self.width(), self.height()
        painter.fillRect(0, 0, w, h, _BACKGROUND)

        index = getattr(self.main, "index", None)
        if index is None or not index.frame_count or w <= 0 or h <= 0:
            painter.end()
            return

        levels = self.levels
        n = 0 if levels is None else len(levels)
        mid = h / 2.0
        reach = mid - 1.0
        last = index.frame_count - 1
        ranges = self.main.selection.ranges
        fps = index.fps or 25.0
        # How far each pixel column reaches from the centre line; -1 where
        # nothing is drawn.  Filled per thumbnail, drawn once at the end.
        # This runs on every step and every frame of playback, so it is all
        # numpy: drawing a line per column cost about 6 ms a paint.
        halves = np.full(w, -1.0, dtype=np.float32)
        cursor_box = None

        labels = self.bar._labels
        step = getattr(self.bar, "interval", 0) or 0
        for pos, label in enumerate(labels):
            f = label.frame_index
            if f is None or f < 0 or f > last:
                continue
            g = label.geometry()
            x0, width = g.left(), g.width()
            kept = any(a <= f <= b for a, b in ranges)
            painter.fillRect(x0, 0, width, h, _KEPT_TINT if kept else _CUT_TINT)
            if f == self.main.current_frame:
                cursor_box = (x0, width)

            x_lo, x_hi = max(0, x0), min(w, x0 + width)
            if not n or x_hi <= x_lo:
                continue
            # This thumbnail's span of sound: from its frame's time to the
            # next thumbnail's - the next frame, or with an interval the
            # next point along, so together they cover the strip's whole
            # stretch of time.  seconds_of() counts from the first frame,
            # which is exactly where element 0 of the levels sits.
            t0 = index.seconds_of(f)
            nxt = labels[pos + 1].frame_index if pos + 1 < len(labels) else -1
            if nxt is not None and f < nxt <= last:
                t1 = index.seconds_of(nxt)
            elif step:
                t1 = t0 + step
            else:
                t1 = index.seconds_of(f + 1) if f < last else t0 + 1.0 / fps
            a = int(round(t0 * LEVELS_PER_SECOND))
            b = min(n, int(round(t1 * LEVELS_PER_SECOND)))
            if b <= a or a >= n or a < 0:
                continue
            seg = levels[a:b]
            # The loudest millisecond under each pixel column.  reduceat
            # takes the maximum from each start to the next, or the single
            # value where a millisecond is wider than a column.
            starts = (np.arange(width) * len(seg)) // width
            cols = np.maximum.reduceat(seg, starts).astype(np.float32)
            if self.scale == "linear":
                # In proportion to the sound's size, with the recording's
                # loud level as full height (see _set_levels).  Anything
                # below the floor still counts as nothing.
                frac = np.where(cols > FLOOR_DB,
                                np.power(10.0, (cols - self._loud_db) / 20.0),
                                0.0)
                frac = np.clip(frac, 0.0, 1.0).astype(np.float32)
            else:
                frac = np.clip((cols - FLOOR_DB) / -FLOOR_DB, 0.0, 1.0)
            reach_px = np.where(frac > 0.0, np.maximum(0.5, frac * reach), -1.0)
            halves[x_lo:x_hi] = reach_px[x_lo - x0:x_hi - x0]

        if n and (halves >= 0).any():
            rows = np.abs(np.arange(h, dtype=np.float32) + 0.5 - mid)
            mask = rows[:, None] <= halves[None, :]
            pixels = np.where(mask, np.uint32(QColor(self.colour).rgba()),
                              np.uint32(0)).astype(np.uint32)
            image = QImage(pixels.data, w, h, 4 * w,
                           QImage.Format.Format_ARGB32)
            painter.drawImage(0, 0, image)
            del image

        painter.setPen(QPen(_CENTRE, 1))
        painter.drawLine(0, int(mid), w, int(mid))
        if cursor_box is not None:
            painter.setPen(QPen(_CURSOR, 1))
            painter.drawRect(cursor_box[0], 0, cursor_box[1] - 1, h - 1)
        painter.end()
