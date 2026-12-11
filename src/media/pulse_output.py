"""Preview sound straight to the sound server, with its true position (Linux).

Why this exists (2.19.0).  Qt's QAudioSink on PipeWire reports how much
sound PipeWire has TAKEN (processedUSecs), not how much has been HEARD, and
between the two sits a queue whose length differs from one Play to the
next.  Measured on his PC by recording the sound card's own monitor while
the preview played sync-test.ts (dev/scripts/monitor-sync.py, 2026-12-10):
within a Play the sound held to +-1 ms against the picture, but from one
Play to the next it landed anywhere in a 60-100 ms range - and Qt's figure
looked the same every time, so nothing on Snipwright's side could see it.
Filmed with a phone the same day, the spread was the same.

Video players avoid this by asking the sound server where the stream they
are playing actually is.  This does the same: it plays through PipeWire's
PulseAudio interface (or PulseAudio itself) with libpulse, and reads
pa_stream_get_time(), which is the position being heard now - the server's
queue and the sound device's own delay already taken off.  The picture's
clock is then anchored to that, every Play.

The sound reaches us as it did for Qt: a _PcmBuffer the decoder fills,
read in the server's write callback (on libpulse's own thread), padded
with silence if the decoder is momentarily behind.

Anything that cannot be set up gives None from PulseOutput.create(), and the
caller plays through Qt as before.  SNIPWRIGHT_QT_AUDIO=1 in the
environment forces that, for comparing the two.
"""

import ctypes
import logging
import os
import sys
import threading
import time

import numpy as np

log = logging.getLogger("snipwright")

_RATE = 48000
_CHANNELS = 2
_FRAME_BYTES = 4                     # s16 stereo

# How much sound the server is asked to keep queued.  Small enough that a
# pause or seek is prompt, large enough that a busy PC does not run it dry;
# whatever the server actually does with it is measured, not assumed.
_TARGET_MS = 100

_CONNECT_TIMEOUT = 2.0

# libpulse constants
_PA_SAMPLE_S16LE = 3
_PA_CONTEXT_NOAUTOSPAWN = 0x0001
_PA_CONTEXT_READY = 4
_PA_CONTEXT_FAILED = 5
_PA_CONTEXT_TERMINATED = 6
_PA_STREAM_READY = 2
_PA_STREAM_FAILED = 3
_PA_STREAM_TERMINATED = 4
_PA_STREAM_INTERPOLATE_TIMING = 0x0002
_PA_STREAM_AUTO_TIMING_UPDATE = 0x0008
_PA_STREAM_ADJUST_LATENCY = 0x2000
_PA_SEEK_RELATIVE = 0


class _SampleSpec(ctypes.Structure):
    _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32),
                ("channels", ctypes.c_uint8)]


class _BufferAttr(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint32) for n in
                ("maxlength", "tlength", "prebuf", "minreq", "fragsize")]


class _TimeVal(ctypes.Structure):
    _fields_ = [("sec", ctypes.c_long), ("usec", ctypes.c_long)]


class _TimingInfo(ctypes.Structure):
    _fields_ = [("timestamp", _TimeVal), ("synchronized_clocks", ctypes.c_int),
                ("sink_usec", ctypes.c_uint64), ("source_usec", ctypes.c_uint64),
                ("transport_usec", ctypes.c_uint64), ("playing", ctypes.c_int),
                ("write_index_corrupt", ctypes.c_int),
                ("write_index", ctypes.c_int64),
                ("read_index_corrupt", ctypes.c_int),
                ("read_index", ctypes.c_int64),
                ("configured_sink_usec", ctypes.c_uint64),
                ("configured_source_usec", ctypes.c_uint64),
                ("since_underrun", ctypes.c_int64)]


_WRITE_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_size_t,
                             ctypes.c_void_p)

_lib = None


def _libpulse():
    global _lib
    if _lib is not None:
        return _lib or None
    _lib = False
    if not sys.platform.startswith("linux"):
        return None
    try:
        lib = ctypes.CDLL("libpulse.so.0")
    except OSError:
        return None
    v, i, u64p = ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint64)
    try:
        for name, res, args in (
            ("pa_threaded_mainloop_new", v, []),
            ("pa_threaded_mainloop_start", i, [v]),
            ("pa_threaded_mainloop_stop", None, [v]),
            ("pa_threaded_mainloop_free", None, [v]),
            ("pa_threaded_mainloop_lock", None, [v]),
            ("pa_threaded_mainloop_unlock", None, [v]),
            ("pa_threaded_mainloop_get_api", v, [v]),
            ("pa_context_new", v, [v, ctypes.c_char_p]),
            ("pa_context_connect", i, [v, ctypes.c_char_p, i, v]),
            ("pa_context_get_state", i, [v]),
            ("pa_context_disconnect", None, [v]),
            ("pa_context_unref", None, [v]),
            ("pa_stream_new", v, [v, ctypes.c_char_p, v, v]),
            ("pa_stream_set_write_callback", None, [v, _WRITE_CB, v]),
            ("pa_stream_connect_playback", i, [v, ctypes.c_char_p, v, i, v, v]),
            ("pa_stream_get_state", i, [v]),
            ("pa_stream_write", i, [v, v, ctypes.c_size_t, v, ctypes.c_int64,
                                    i]),
            ("pa_stream_get_time", i, [v, u64p]),
            ("pa_stream_get_timing_info", ctypes.POINTER(_TimingInfo), [v]),
            ("pa_stream_disconnect", i, [v]),
            ("pa_stream_unref", None, [v]),
        ):
            fn = getattr(lib, name)
            fn.restype = res
            fn.argtypes = args
    except AttributeError:
        return None
    _lib = lib
    return lib


class PulseOutput:
    """One connection to the sound server; a fresh stream for every Play."""

    @classmethod
    def create(cls):
        """A connected output, or None (then Qt plays the sound)."""
        if os.environ.get("SNIPWRIGHT_QT_AUDIO"):
            return None
        pa = _libpulse()
        if pa is None:
            return None
        out = cls(pa)
        if not out._connect():
            out.close()
            return None
        return out

    def __init__(self, pa):
        self._pa = pa
        self._loop = None
        self._ctx = None
        self._stream = None
        self._buffer = None
        self._volume = 1.0
        self._written = 0                 # bytes written this Play
        self.padded = []                  # (stream byte offset, silence bytes)
        # The device's delay as reported once a Play has settled (see
        # delays()).  Early in a stream it reads 0 or moves about, and the
        # picture anchors just then; adding a moving figure brought back the
        # very Play-to-Play spread this module exists to remove.
        self._sink_usec = 0
        self._lock = threading.Lock()     # guards _buffer/_volume for the callback
        # Kept referenced: libpulse calls it from its own thread.
        self._write_cb = _WRITE_CB(self._on_write)

    # -- connection ------------------------------------------------------

    def _connect(self):
        pa = self._pa
        self._loop = pa.pa_threaded_mainloop_new()
        if not self._loop:
            return False
        self._ctx = pa.pa_context_new(
            pa.pa_threaded_mainloop_get_api(self._loop), b"Snipwright")
        if not self._ctx:
            return False
        if pa.pa_context_connect(self._ctx, None, _PA_CONTEXT_NOAUTOSPAWN,
                                 None) < 0:
            return False
        if pa.pa_threaded_mainloop_start(self._loop) < 0:
            return False
        # Polled rather than waited on: a server that never answers must not
        # hang start-up.
        deadline = time.monotonic() + _CONNECT_TIMEOUT
        while True:
            state = self._locked(pa.pa_context_get_state, self._ctx)
            if state == _PA_CONTEXT_READY:
                return True
            if state in (_PA_CONTEXT_FAILED, _PA_CONTEXT_TERMINATED):
                return False
            if time.monotonic() > deadline:
                return False
            time.sleep(0.005)

    def usable(self):
        if not self._ctx:
            return False
        return (self._locked(self._pa.pa_context_get_state, self._ctx)
                == _PA_CONTEXT_READY)

    def close(self):
        pa = self._pa
        if self._loop:
            self.stop()
            if self._ctx:
                self._locked(pa.pa_context_disconnect, self._ctx)
            pa.pa_threaded_mainloop_stop(self._loop)
        if self._ctx:
            pa.pa_context_unref(self._ctx)
            self._ctx = None
        if self._loop:
            pa.pa_threaded_mainloop_free(self._loop)
            self._loop = None

    def _locked(self, fn, *args):
        self._pa.pa_threaded_mainloop_lock(self._loop)
        try:
            return fn(*args)
        finally:
            self._pa.pa_threaded_mainloop_unlock(self._loop)

    # -- playback --------------------------------------------------------

    def set_volume(self, vol01):
        with self._lock:
            self._volume = max(0.0, min(1.0, float(vol01)))

    def start(self, buffer):
        """Start playing from `buffer` (a _PcmBuffer).  Returns at once; the
        server asks for sound through the write callback."""
        self.stop()
        pa = self._pa
        with self._lock:
            self._buffer = buffer
            self._written = 0
            self.padded = []
        spec = _SampleSpec(_PA_SAMPLE_S16LE, _RATE, _CHANNELS)
        target = _RATE * _FRAME_BYTES * _TARGET_MS // 1000
        none = 0xFFFFFFFF
        attr = _BufferAttr(none, target, none, none, none)
        flags = (_PA_STREAM_INTERPOLATE_TIMING | _PA_STREAM_AUTO_TIMING_UPDATE
                 | _PA_STREAM_ADJUST_LATENCY)
        pa.pa_threaded_mainloop_lock(self._loop)
        try:
            stream = pa.pa_stream_new(self._ctx, b"Preview",
                                      ctypes.byref(spec), None)
            if not stream:
                return False
            pa.pa_stream_set_write_callback(stream, self._write_cb, None)
            if pa.pa_stream_connect_playback(stream, None, ctypes.byref(attr),
                                             flags, None, None) < 0:
                pa.pa_stream_unref(stream)
                return False
            self._stream = stream
            return True
        finally:
            pa.pa_threaded_mainloop_unlock(self._loop)

    def stop(self):
        stream, self._stream = self._stream, None
        if stream:
            pa = self._pa
            pa.pa_threaded_mainloop_lock(self._loop)
            try:
                pa.pa_stream_set_write_callback(stream, _WRITE_CB(), None)
                pa.pa_stream_disconnect(stream)
                pa.pa_stream_unref(stream)
            finally:
                pa.pa_threaded_mainloop_unlock(self._loop)
        with self._lock:
            self._buffer = None

    def running(self):
        """Whether a Play's stream is open."""
        return bool(self._stream)

    def failed(self):
        """Whether the current stream has failed (server gone, device lost)."""
        stream = self._stream
        if not stream:
            return False
        return self._locked(self._pa.pa_stream_get_state, stream) in (
            _PA_STREAM_FAILED, _PA_STREAM_TERMINATED)

    def position(self, include_device=True):
        """Seconds of this Play's sound heard so far, or None before the
        server has any timing for it.

        pa_stream_get_time() is the read position less the sink's latency:
        what is coming out of the speaker now.  Without include_device the
        sink's latency is added back - Settings > Sound's "Allow for the
        sound device's delay" turned off, which is then the point where the
        server takes the sound, like Qt's figure.
        """
        stream = self._stream
        if not stream:
            return None
        pa = self._pa
        usec = ctypes.c_uint64(0)
        pa.pa_threaded_mainloop_lock(self._loop)
        try:
            if pa.pa_stream_get_state(stream) != _PA_STREAM_READY:
                return None
            if pa.pa_stream_get_time(stream, ctypes.byref(usec)) < 0:
                return None
            pos = usec.value / 1_000_000.0
            if not include_device:
                sink = self._sink_usec
                if not sink:
                    info = pa.pa_stream_get_timing_info(stream)
                    sink = info.contents.sink_usec if info else 0
                pos += sink / 1_000_000.0
            return pos
        finally:
            pa.pa_threaded_mainloop_unlock(self._loop)

    def delays(self):
        """(queued in the server, in the sound device) in seconds, for the
        log; None when not known.

        Queued is what has been written less what the server has taken, by
        the interpolated clock: the timing info's own read and write indexes
        are only as fresh as its last update (up to a second), and read back
        as a queue growing to 0.6 s and collapsing again.
        """
        stream = self._stream
        if not stream:
            return None
        taken = self.position(include_device=False)
        if taken is None:
            return None
        pa = self._pa
        pa.pa_threaded_mainloop_lock(self._loop)
        try:
            info = pa.pa_stream_get_timing_info(stream)
            if not info:
                return None
            if info.contents.sink_usec:
                self._sink_usec = info.contents.sink_usec
            device = info.contents.sink_usec / 1_000_000.0
        finally:
            pa.pa_threaded_mainloop_unlock(self._loop)
        with self._lock:
            written = self._written / (_RATE * _FRAME_BYTES)
        return max(0.0, written - taken), device

    # -- libpulse's thread -----------------------------------------------

    def _on_write(self, stream, nbytes, _userdata):
        try:
            n = int(nbytes) - int(nbytes) % _FRAME_BYTES
            if n <= 0:
                return
            with self._lock:
                buffer, volume = self._buffer, self._volume
                at = self._written
                self._written += n
            data = buffer.read(n) if buffer is not None else b""
            if len(data) < n:
                self.padded.append((at + len(data), n - len(data)))
                # The decoder is momentarily behind (or done): silence, so
                # the stream never stalls - as the Qt source did.
                data = data + bytes(n - len(data))
            if volume < 0.999:
                pcm = np.frombuffer(data, dtype=np.int16).astype(np.float32)
                data = (pcm * volume).astype(np.int16).tobytes()
            # free_cb NULL: libpulse copies the data.
            self._pa.pa_stream_write(stream, data, len(data), None, 0,
                                     _PA_SEEK_RELATIVE)
        except Exception:
            # Never let an exception cross into libpulse's thread.
            pass
