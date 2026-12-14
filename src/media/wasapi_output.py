"""Preview sound straight to Windows audio, with its true position (WASAPI).

The Windows counterpart of media/pulse_output.py, for the same reason
(2.19.0).  Qt's QAudioSink reports how much sound it has handed on, not
how much has been HEARD, and the queue between the two differs from one
Play to the next.  Measured on his Windows 10 VM by recording the output
with WASAPI loopback while the preview played sync-test.ts
(dev/scripts/monitor-sync-win.py, 2026-12-11): each Play steady to +-1 ms,
but Plays landing anywhere in a 55-90 ms range - the same as Linux on Qt.

This plays through WASAPI in shared mode with plain ctypes (no extra
package), and reads IAudioClock::GetPosition(): the stream position of the
sound playing now, with the QueryPerformanceCounter time it was taken at,
so it can be carried forward to any moment.  The picture's clock follows
that, as on Linux.

All COM work happens on one thread per Play, which also feeds the device;
the UI thread only reads the last position it published.  WASAPI's
interfaces are not used across threads.

Anything that cannot be set up gives None from WasapiOutput.create(), and
the caller plays through Qt as before.  SNIPWRIGHT_QT_AUDIO=1 forces that.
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
_BUFFER_MS = 100                     # what WASAPI is asked to hold
_POLL = 0.005

_CLSCTX_ALL = 0x17
_COINIT_MULTITHREADED = 0x0
_E_RENDER = 0
_E_CONSOLE = 0
_SHARED = 0
_AUTOCONVERTPCM = 0x80000000
_SRC_DEFAULT_QUALITY = 0x08000000


class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16),
                ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]

    def __init__(self, text):
        super().__init__()
        h = text.replace("-", "")
        self.d1 = int(h[0:8], 16)
        self.d2 = int(h[8:12], 16)
        self.d3 = int(h[12:16], 16)
        for i in range(8):
            self.d4[i] = int(h[16 + 2 * i:18 + 2 * i], 16)


class _WaveFormatEx(ctypes.Structure):
    # WAVEFORMATEX is byte-packed (18 bytes).  Python 3.14 warns that _pack_
    # without _layout_ will be an error from 3.19; "ms" is the layout it
    # already used, and older Pythons ignore the attribute.
    _layout_ = "ms"
    _pack_ = 1
    _fields_ = [("wFormatTag", ctypes.c_uint16), ("nChannels", ctypes.c_uint16),
                ("nSamplesPerSec", ctypes.c_uint32),
                ("nAvgBytesPerSec", ctypes.c_uint32),
                ("nBlockAlign", ctypes.c_uint16),
                ("wBitsPerSample", ctypes.c_uint16), ("cbSize", ctypes.c_uint16)]


_CLSID_ENUMERATOR = _GUID("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_ENUMERATOR = _GUID("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_AUDIO_CLIENT = _GUID("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
_IID_RENDER_CLIENT = _GUID("F294ACFC-3146-4483-A7BF-ADDCA7C260E2")
_IID_AUDIO_CLOCK = _GUID("CD63314F-3FBA-4A1B-812C-EF96358728E7")


def _method(obj, index, *argtypes):
    """Method `index` of the COM object `obj` (a c_void_p), as a callable."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
    proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
    fn = proto(vtable[0][index])
    return lambda *args: fn(obj, *args)


def _release(obj):
    if obj:
        try:
            _method(obj, 2)()
        except Exception:
            pass


class _ComError(Exception):
    pass


def _ok(hr, what):
    if hr < 0:
        raise _ComError("%s failed (0x%08X)" % (what, hr & 0xFFFFFFFF))


def _qpc_100ns():
    k32 = ctypes.windll.kernel32
    count, freq = ctypes.c_int64(), ctypes.c_int64()
    k32.QueryPerformanceCounter(ctypes.byref(count))
    k32.QueryPerformanceFrequency(ctypes.byref(freq))
    return count.value * 10_000_000 // freq.value


class _Device:
    """One Play's WASAPI stream.  Every method runs on the Play's thread."""

    def __init__(self):
        self.enum = self.device = self.client = None
        self.render = self.clock = None
        self.frames = 0
        self.freq = 0

    def connect(self):
        ole = ctypes.windll.ole32
        enum = ctypes.c_void_p()
        _ok(ole.CoCreateInstance(ctypes.byref(_CLSID_ENUMERATOR), None,
                                 _CLSCTX_ALL, ctypes.byref(_IID_ENUMERATOR),
                                 ctypes.byref(enum)), "CoCreateInstance")
        self.enum = enum
        dev = ctypes.c_void_p()
        _ok(_method(enum, 4, ctypes.c_int, ctypes.c_int,
                    ctypes.POINTER(ctypes.c_void_p))(
            _E_RENDER, _E_CONSOLE, ctypes.byref(dev)), "GetDefaultAudioEndpoint")
        self.device = dev
        client = ctypes.c_void_p()
        _ok(_method(dev, 3, ctypes.POINTER(_GUID), ctypes.c_uint32,
                    ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(_IID_AUDIO_CLIENT), _CLSCTX_ALL, None,
            ctypes.byref(client)), "Activate")
        self.client = client
        wfx = _WaveFormatEx(1, _CHANNELS, _RATE, _RATE * _FRAME_BYTES,
                            _FRAME_BYTES, 16, 0)
        _ok(_method(client, 3, ctypes.c_int, ctypes.c_uint32, ctypes.c_int64,
                    ctypes.c_int64, ctypes.POINTER(_WaveFormatEx),
                    ctypes.c_void_p)(
            _SHARED, _AUTOCONVERTPCM | _SRC_DEFAULT_QUALITY,
            _BUFFER_MS * 10_000, 0, ctypes.byref(wfx), None), "Initialize")
        frames = ctypes.c_uint32()
        _ok(_method(client, 4, ctypes.POINTER(ctypes.c_uint32))(
            ctypes.byref(frames)), "GetBufferSize")
        self.frames = frames.value
        render = ctypes.c_void_p()
        _ok(_method(client, 14, ctypes.POINTER(_GUID),
                    ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(_IID_RENDER_CLIENT), ctypes.byref(render)),
            "GetService(render)")
        self.render = render
        clock = ctypes.c_void_p()
        _ok(_method(client, 14, ctypes.POINTER(_GUID),
                    ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(_IID_AUDIO_CLOCK), ctypes.byref(clock)),
            "GetService(clock)")
        self.clock = clock
        freq = ctypes.c_uint64()
        _ok(_method(clock, 3, ctypes.POINTER(ctypes.c_uint64))(
            ctypes.byref(freq)), "GetFrequency")
        self.freq = freq.value

    def padding(self):
        pad = ctypes.c_uint32()
        _ok(_method(self.client, 6, ctypes.POINTER(ctypes.c_uint32))(
            ctypes.byref(pad)), "GetCurrentPadding")
        return pad.value

    def write(self, data):
        n = len(data) // _FRAME_BYTES
        ptr = ctypes.c_void_p()
        _ok(_method(self.render, 3, ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_void_p))(n, ctypes.byref(ptr)),
            "GetBuffer")
        ctypes.memmove(ptr, data, len(data))
        _ok(_method(self.render, 4, ctypes.c_uint32, ctypes.c_uint32)(n, 0),
            "ReleaseBuffer")

    def start(self):
        _ok(_method(self.client, 10)(), "Start")

    def stop(self):
        if self.client:
            _method(self.client, 11)()

    def position(self):
        """(seconds heard, QPC time in 100 ns units) from IAudioClock."""
        pos, qpc = ctypes.c_uint64(), ctypes.c_uint64()
        _ok(_method(self.clock, 4, ctypes.POINTER(ctypes.c_uint64),
                    ctypes.POINTER(ctypes.c_uint64))(
            ctypes.byref(pos), ctypes.byref(qpc)), "GetPosition")
        return pos.value / self.freq, qpc.value

    def latency(self):
        lat = ctypes.c_int64()
        _ok(_method(self.client, 5, ctypes.POINTER(ctypes.c_int64))(
            ctypes.byref(lat)), "GetStreamLatency")
        return lat.value / 10_000_000.0

    def close(self):
        for name in ("clock", "render", "client", "device", "enum"):
            _release(getattr(self, name))
            setattr(self, name, None)


class WasapiOutput:
    """Windows audio output; a fresh WASAPI stream (and thread) every Play."""

    @classmethod
    def create(cls):
        """An output, or None (then Qt plays the sound)."""
        if not sys.platform.startswith("win") or os.environ.get(
                "SNIPWRIGHT_QT_AUDIO"):
            return None
        out = cls()
        if not out._probe():
            return None
        return out

    def __init__(self):
        self._lock = threading.Lock()
        self._volume = 1.0
        self._thread = None
        self._stop = None
        self._snap = None              # (seconds heard, qpc 100 ns)
        self._written = 0
        self._latency = None
        self._failed = False
        self.padded = []

    def _probe(self):
        """Open and close a stream once, on a thread of its own, to be sure
        WASAPI works here before relying on it."""
        result = []

        def probe():
            ole = ctypes.windll.ole32
            ole.CoInitializeEx(None, _COINIT_MULTITHREADED)
            dev = _Device()
            try:
                dev.connect()
                result.append(True)
            except Exception as exc:
                log.debug("audio: WASAPI probe failed: %s", exc)
            finally:
                dev.close()
                ole.CoUninitialize()

        t = threading.Thread(target=probe, name="wasapi-probe", daemon=True)
        t.start()
        t.join(3.0)
        return bool(result)

    def usable(self):
        return not self._failed

    def close(self):
        self.stop()

    def set_volume(self, vol01):
        with self._lock:
            self._volume = max(0.0, min(1.0, float(vol01)))

    def start(self, buffer):
        self.stop()
        self._snap = None
        self._latency = None
        self._written = 0
        self.padded = []
        self._failed = False
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(buffer, self._stop), name="wasapi-play",
            daemon=True)
        self._thread.start()
        return True

    def stop(self):
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None:
            self._thread.join(1.0)
        self._thread = None
        self._stop = None
        self._snap = None

    def running(self):
        """Whether a Play's stream is open."""
        return self._thread is not None

    def failed(self):
        return self._failed

    def position(self, include_device=True):
        """Seconds of this Play's sound heard so far, or None before the
        device reports any.  include_device is accepted for the same
        interface as PulseOutput; IAudioClock's position is always of the
        sound being heard."""
        snap = self._snap
        if snap is None:
            return None
        heard, at = snap
        if heard <= 0.0:
            return None
        return heard + max(0.0, (_qpc_100ns() - at) / 10_000_000.0)

    def delays(self):
        """(queued, device latency) in seconds, for the log."""
        heard = self.position()
        if heard is None or self._latency is None:
            return None
        with self._lock:
            written = self._written / (_RATE * _FRAME_BYTES)
        return max(0.0, written - heard), self._latency

    # -- the Play's thread ----------------------------------------------

    def _fill(self, dev, buffer, frames):
        n = frames * _FRAME_BYTES
        with self._lock:
            volume = self._volume
            at = self._written
            self._written += n
        data = buffer.read(n)
        if len(data) < n:
            self.padded.append((at + len(data), n - len(data)))
            data = data + bytes(n - len(data))
        if volume < 0.999:
            pcm = np.frombuffer(data, dtype=np.int16).astype(np.float32)
            data = (pcm * volume).astype(np.int16).tobytes()
        dev.write(data)

    def _run(self, buffer, stop):
        ole = ctypes.windll.ole32
        ole.CoInitializeEx(None, _COINIT_MULTITHREADED)
        dev = _Device()
        try:
            dev.connect()
            self._latency = dev.latency()
            self._fill(dev, buffer, dev.frames)
            dev.start()
            while not stop.is_set():
                free = dev.frames - dev.padding()
                if free > 0:
                    self._fill(dev, buffer, free)
                self._snap = dev.position()
                time.sleep(_POLL)
        except Exception as exc:
            # A device unplugged or changed mid-Play lands here.
            self._failed = True
            log.warning("audio: Windows audio output stopped: %s", exc)
        finally:
            try:
                dev.stop()
            except Exception:
                pass
            dev.close()
            ole.CoUninitialize()
