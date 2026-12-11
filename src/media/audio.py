"""Playback audio for Snipwright.

Audio is decoded with PyAV (only the audio stream - cheap, and crucially no
video decoding to fight the video preview or spam the console) and played
through the sound server directly on Linux (media/pulse_output.py, which
knows where the sound being HEARD is - Qt's sink does not, see there), and
through Qt's QAudioSink elsewhere, in PULL mode:

    PyAV decode thread  ->  PCM ring buffer  ->  QAudioSink pulls (its thread)

A background thread seeks to the requested position, resamples everything to a
fixed s16 / stereo / 48 kHz format, and tops up a small ring buffer.  Qt's
audio sink pulls PCM straight from that buffer on its own thread via a
QIODevice, so the main/UI thread does no audio work during playback (which is
what kept the video preview from stuttering).

Every play_from() is a fresh start (resume after a pause is always a play_from
with an explicit position), which keeps the state simple and robust.

If PyAV or Qt Multimedia isn't available the controller becomes a silent no-op
so the rest of the application is unaffected.  (On Linux, Qt Multimedia ships
in the full PySide6 / PySide6-Addons package.)
"""

import sys
import time
import threading
import logging

from utils.applog import log_verbose
from utils.sound_delay import OutputDelay

try:
    from media.pulse_output import PulseOutput
except Exception:                       # numpy or ctypes missing
    PulseOutput = None
try:
    from media.wasapi_output import WasapiOutput
except Exception:
    WasapiOutput = None

log = logging.getLogger("snipwright")

try:
    import av
    from av.audio.resampler import AudioResampler
    _HAVE_AV = True
except Exception:
    _HAVE_AV = False

try:
    from PySide6.QtMultimedia import (
        QAudio,
        QAudioFormat,
        QAudioSink,
        QMediaDevices,
    )
    from PySide6.QtCore import QIODevice
    _HAVE_QT_AUDIO = True
except Exception:
    _HAVE_QT_AUDIO = False


# Fixed output format - the resampler downmixes/converts any source to this.
_RATE = 48000
_CHANNELS = 2
_BYTES_PER_SAMPLE = 2          # s16
_FRAME_BYTES = _CHANNELS * _BYTES_PER_SAMPLE

# Codec names as a user knows them, for the Select Stream menu.  A late-
# starting audio-description track can report mp3 before its packets are
# parsed; both are MPEG audio to the user, as VideoReDo labels them.
_CODEC_LABELS = {
    "mp1": "MPEG", "mp2": "MPEG", "mp3": "MPEG", "mp3float": "MPEG",
    "mp2float": "MPEG", "aac": "AAC", "aac_latm": "AAC", "ac3": "AC-3",
    "eac3": "E-AC-3", "dts": "DTS", "truehd": "TrueHD", "flac": "FLAC",
    "pcm_bluray": "LPCM", "opus": "Opus", "vorbis": "Vorbis",
    "mpeg2video": "MPEG-2", "h264": "H.264", "hevc": "HEVC",
    "mpeg1video": "MPEG-1", "vc1": "VC-1", "av1": "AV1",
}
_DISPOSITION_VISUAL_IMPAIRED = 0x100     # AV_DISPOSITION_VISUAL_IMPAIRED


def _nth_stream(container, kind, n):
    """The n-th stream of `kind` ("audio"/"video"), or the first, or None."""
    found = [s for s in container.streams if s.type == kind]
    if not found:
        return None
    return found[n] if 0 <= n < len(found) else found[0]


def describe_streams(container):
    """The video and audio tracks of an open container, for Select Stream.

    {"video": [track, ...], "audio": [track, ...]}, each track a dict with
    "pid" (the transport-stream PID, or None), "codec", "channels" (0 when
    the header does not say - a late-starting audio-description track does
    not until its packets are read), "language", "ad" (flagged for the
    visually impaired) and "size" ("720x576", video only).  Words are left
    to the caller, which translates them.
    """
    out = {"video": [], "audio": []}
    for s in container.streams:
        if s.type not in out:
            continue
        cc = s.codec_context
        name = getattr(cc, "name", "") or ""
        try:
            disp = int(s.disposition)
        except Exception:
            disp = 0
        track = {
            "pid": s.id if getattr(s, "id", 0) else None,
            "codec": _CODEC_LABELS.get(name, name.upper() or "?"),
            "channels": int(getattr(cc, "channels", 0) or 0)
            if s.type == "audio" else 0,
            "language": (s.metadata or {}).get("language", ""),
            "ad": bool(disp & _DISPOSITION_VISUAL_IMPAIRED),
            "size": (f"{cc.width}x{cc.height}"
                     if s.type == "video" and getattr(cc, "width", 0) else ""),
        }
        out[s.type].append(track)
    return out


# Keep the decode roughly half a second ahead - enough to avoid underruns,
# small enough that a seek doesn't leave much stale audio to discard.
_MAX_BUFFER_BYTES = _RATE * _FRAME_BYTES // 2

# Decoded sound to have in hand before the output is opened.  The output
# fills its own buffer the moment it opens (186-335 ms of reads, measured)
# and is given SILENCE for whatever is not decoded yet; the real sound then
# queued behind it, up to a third of a second late for the whole play.
# Must stay below _MAX_BUFFER_BYTES, where the decoder pauses.
_PREFILL_BYTES = _RATE * _FRAME_BYTES * 2 // 5

# How long the picture waits for that.  Past it - a slow network drive - the
# picture starts, and the sound joins it later at the right place.
_START_WAIT = 1.5


class _PcmBuffer:
    """A thread-safe FIFO of raw PCM bytes."""

    def __init__(self):
        self._buf = bytearray()
        self._lock = threading.Lock()

    def write(self, data):
        with self._lock:
            self._buf.extend(data)

    def read(self, n):
        with self._lock:
            if n >= len(self._buf):
                chunk = bytes(self._buf)
                self._buf.clear()
            else:
                chunk = bytes(self._buf[:n])
                del self._buf[:n]
            return chunk

    def size(self):
        with self._lock:
            return len(self._buf)

    def clear(self):
        with self._lock:
            self._buf.clear()


class _DecodeThread(threading.Thread):
    """Decodes the audio stream from `start_seconds`, resampling to the fixed
    output format, and feeds the PCM buffer (throttled to stay ~just ahead)."""

    def __init__(self, buffer, path, start_seconds, audio_track=0):
        super().__init__(daemon=True)
        self._buffer = buffer
        self._path = path
        self._audio_track = int(audio_track)
        # A position before the track begins - an audio-description track
        # can start minutes into a recording - plays silence until it does,
        # rather than the track's opening at the wrong moment.
        self._silence = max(0.0, -float(start_seconds))
        self._start = max(0.0, float(start_seconds))
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def _pump(self, gen, resampler, start_offset, tb):
        """Decode/resample/write audio from `gen` until stopped or EOF.

        Returns (decoded, written, skipped, decode_errs, resample_errs).
        Decodes packet-by-packet so a single undecodable packet (common in
        broadcast TS, and after a QSF remux) is skipped rather than aborting the
        whole decode - aborting would silently kill playback for many seconds.
        """
        n_decoded = n_written = n_skipped = dec_err = res_err = 0
        # Bytes to leave off the front of the first frame kept; None until
        # that frame is reached.
        trim = None
        # Where the next frame starts, in container-relative seconds, for
        # frames that arrive without a timestamp of their own.  A Blu-ray
        # rip's TrueHD in Matroska is laced: of 400 packets after a seek,
        # 397 had no pts.  Those frames used to pass the skip below
        # unchecked, so after a jump the sound began at the video keyframe
        # the seek landed on - 0.6-0.8 s of earlier sound, playing that
        # much late (Iron Man, 2026-12-10, measured against ffmpeg).
        next_at = None
        for packet in gen:
            if self._stop_event.is_set():
                break

            try:
                frames = packet.decode()
            except Exception:
                dec_err += 1
                continue    # skip the bad packet, keep going

            for frame in frames:
                n_decoded += 1
                # Seeking lands on a packet at or before the target; skip the
                # few frames that precede where we actually want to start.
                # Compare in container-relative (0-based) seconds.
                base0 = None
                if frame.pts is not None and tb:
                    base0 = (frame.pts - start_offset) * tb
                elif next_at is not None:
                    base0 = next_at
                if base0 is not None and frame.sample_rate:
                    next_at = base0 + frame.samples / frame.sample_rate
                if base0 is not None:
                    if base0 < self._start - 0.05:
                        n_skipped += 1
                        continue
                    # The first frame kept usually starts a little before the
                    # point asked for; playing all of it made the sound that
                    # much late (13-40 ms, measured).
                    if trim is None:
                        trim = max(0, round(
                            (self._start - base0) * _RATE)) * _FRAME_BYTES

                try:
                    chunks = resampler.resample(frame)
                except Exception:
                    res_err += 1
                    continue

                if not isinstance(chunks, list):
                    chunks = [chunks]

                for out in chunks:
                    if out is None:
                        continue
                    try:
                        data = out.to_ndarray().tobytes()
                        if trim:
                            cut = min(trim, len(data))
                            data = data[cut:]
                            trim -= cut
                        self._buffer.write(data)
                        n_written += 1
                    except Exception:
                        pass

            # Stay only just ahead - wait here if we've buffered enough.
            while (
                    not self._stop_event.is_set()
                    and self._buffer.size() > _MAX_BUFFER_BYTES
            ):
                time.sleep(0.02)

        return n_decoded, n_written, n_skipped, dec_err, res_err

    def _pad_silence(self):
        """Write self._silence seconds of silence, throttled like _pump."""
        left = int(self._silence * _RATE) * _FRAME_BYTES
        chunk = (_RATE // 10) * _FRAME_BYTES
        while left > 0 and not self._stop_event.is_set():
            n = min(chunk, left)
            self._buffer.write(bytes(n))
            left -= n
            while (
                    not self._stop_event.is_set()
                    and self._buffer.size() > _MAX_BUFFER_BYTES
            ):
                time.sleep(0.02)

    def run(self):
        import os
        name = os.path.basename(self._path)
        if self._silence > 0:
            self._pad_silence()
            if self._stop_event.is_set():
                return
        try:
            container = av.open(self._path)
        except Exception as exc:
            log.warning("audio: could not open %s (%s)", name, exc)
            return

        try:
            astream = _nth_stream(container, "audio", self._audio_track)
            if astream is None:
                log.warning("audio: %s has no audio stream", name)
                return

            try:
                resampler = AudioResampler(
                    format="s16",
                    layout="stereo",
                    rate=_RATE,
                )
            except Exception as exc:
                log.warning("audio: resampler init failed (%s)", exc)
                return

            codec = getattr(astream.codec_context, "name", "?")
            start_offset = astream.start_time or 0
            tb = float(astream.time_base) if astream.time_base else 0.0
            seek_mode = "none"
            totals = (0, 0, 0, 0, 0)

            if self._start <= 0:
                totals = self._pump(
                    container.demux(astream), resampler, start_offset, tb
                )
            else:
                # Seek to the requested time, then decode the audio stream from
                # there.  Two seek strategies, ordered by container:
                #
                #   * audio-stream seek - lands right on the target and seeks in
                #     the audio timeline, so it copes natively with an audio/
                #     video start-time offset (common in broadcast MPEG-TS) and
                #     keeps preview A/V perfectly in sync.
                #   * video-stream seek - uses the video keyframe index.  Needed
                #     for disc rips (Matroska), whose audio has no seek index -
                #     there an audio seek blocks for tens of seconds and lands
                #     nowhere.  Disc rips have no start-time offset, so leading
                #     with the video index introduces no drift.
                #
                # So: audio-first for MPEG-TS captures (tight sync), video-first
                # for everything else (robust).  A whole-container seek is the
                # last resort.  We keep the first strategy that produces sound.
                vstream = next(
                    (s for s in container.streams if s.type == "video"), None
                )
                fmt = (getattr(container.format, "name", "") or "").lower()
                ts_like = "mpegts" in fmt or "mpeg2video" in fmt

                audio_attempt = (
                    ("stream", astream,
                     start_offset + int(self._start / astream.time_base))
                    if astream.time_base else None
                )
                video_attempt = (
                    ("video", vstream,
                     (vstream.start_time or 0)
                     + int(self._start / vstream.time_base))
                    if (vstream is not None and vstream.time_base) else None
                )

                if ts_like:
                    ordered = [audio_attempt, video_attempt]
                else:
                    ordered = [video_attempt, audio_attempt]

                attempts = [a for a in ordered if a is not None]
                attempts.append(
                    ("container", None, int(self._start * 1_000_000))
                )
                for mode, strm, offset in attempts:
                    if self._stop_event.is_set():
                        break
                    try:
                        if strm is not None:
                            container.seek(offset, stream=strm, backward=True)
                        else:
                            container.seek(offset, backward=True)
                    except Exception as exc:
                        log.debug(
                            "audio: %s-seek to %.2fs failed (%s)",
                            mode, self._start, exc,
                        )
                        continue
                    totals = self._pump(
                        container.demux(astream), resampler, start_offset, tb
                    )
                    seek_mode = mode
                    # Keep the first strategy that produced sound (or stop early
                    # if a newer seek has already superseded this one).
                    if totals[1] > 0 or self._stop_event.is_set():
                        break

            n_decoded, n_written, n_skipped, dec_err, res_err = totals

            if n_written == 0 and (n_decoded or dec_err or n_skipped):
                log.warning(
                    "audio: no sound from %s [codec=%s start=%.2fs seek=%s "
                    "decoded=%d skipped=%d wrote=%d decode_err=%d resample_err=%d]",
                    name, codec, self._start, seek_mode,
                    n_decoded, n_skipped, n_written, dec_err, res_err,
                )
            else:
                # Verbose only - one line per play, and it says nothing that
                # matters unless sound is being investigated.  The warning
                # above, for a play that produced no sound, always logs.
                log_verbose(
                    log,
                    "audio: %s start=%.2fs seek=%s decoded=%d wrote=%d skipped=%d",
                    name, self._start, seek_mode, n_decoded, n_written, n_skipped,
                )
        except Exception:
            pass
        finally:
            try:
                container.close()
            except Exception:
                pass


if _HAVE_QT_AUDIO:

    class _AudioSource(QIODevice):
        """Pull-mode source: Qt's audio sink reads PCM from here on its own
        thread.  Pads with silence if the decoder is momentarily behind, so
        the sink never stalls."""

        def __init__(self, buffer):
            super().__init__()
            self._buffer = buffer

        def set_buffer(self, buffer):
            self._buffer = buffer

        def isSequential(self):
            return True

        def bytesAvailable(self):
            # Claim plenty so the sink keeps pulling; readData pads with
            # silence when the decoder hasn't caught up.  The sink still paces
            # consumption by the audio clock regardless of this value.
            return _RATE * _FRAME_BYTES + super().bytesAvailable()

        def readData(self, maxlen):
            n = int(maxlen)
            if n <= 0:
                return bytes()
            data = self._buffer.read(n)
            if len(data) < n:
                data = data + bytes(n - len(data))
            return data

        def writeData(self, data):
            return 0


class AudioController:
    """Plays the loaded source's audio during real-time playback."""

    def __init__(self, volume=0.8, latency_ms=0):
        self.available = _HAVE_AV and _HAVE_QT_AUDIO

        self._source = None
        self._volume = max(0.0, min(1.0, float(volume)))
        self._latency = float(latency_ms) / 1000.0

        # The sound device's own delay after the sound server takes the
        # sound (Linux; see utils/sound_delay.py).  playing_for() holds the
        # picture back by it.  Read once the sound is under way on each Play
        # (a sleeping device has nothing to read), so the first Play after
        # start-up uses none and every later one the last reading.
        self.output_delay = OutputDelay()
        self.allow_output_delay = True
        self._delay_asked = False

        self._sink = None
        self._src = None
        self._direct = None   # PulseOutput (Linux) or WasapiOutput (Windows)
        # Whether playing_for() is the sound server's smooth position of the
        # sound being heard (the direct output), which the picture can
        # follow throughout a Play, rather than Qt's stepped figure.
        self.true_position = False
        self._delay_logged = None
        self._buffer = _PcmBuffer()
        self._decoder = None
        self._play_start = 0.0
        self._active = False

        # Between play_from() and the output opening - see playing_for().
        self._pending = False
        self._asked_at = 0.0        # when play_from() was called
        self._opened_at = 0.0       # when the output was opened
        self._released_at = None    # when the picture stopped waiting
        self._dropped = 0           # bytes dropped to catch it up

        # Difference between the video and audio streams' start times
        # (video_start - audio_start), in seconds.  Broadcast .ts files mux
        # the audio starting a little before the video by a per-recording
        # amount; we add this to every audio seek so the sound lines up with
        # the picture without any manual per-file tuning.  Set in set_source.
        self._av_start_delay = 0.0

        # Which audio track plays (Tools -> Select Stream), counted among the
        # source's audio tracks, and every track's description for the menu.
        # Playback only: an export keeps every track whichever is chosen.
        self._audio_track = 0
        self.tracks = {"video": [], "audio": []}

        # The device last announced at INFO.  The sink is rebuilt before
        # playback whenever it is missing or in an error state, so without
        # this the same "output device ready" line appeared on every play.
        # A genuine change of device still deserves an INFO line.
        self._announced_device = None

        if self.available:
            self._fmt = QAudioFormat()
            self._fmt.setSampleRate(_RATE)
            self._fmt.setChannelCount(_CHANNELS)
            self._fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)

            if not self._open_direct():
                self._create_sink()

    def _open_direct(self):
        """Play through the sound server directly, if it can be reached
        (Linux).  Returns True if it is in use."""
        if sys.platform.startswith("win"):
            maker, route = WasapiOutput, "Windows audio (WASAPI)"
        else:
            maker, route = PulseOutput, "the sound server (PulseAudio interface)"
        if maker is None:
            return False
        if self._direct is not None:
            if self._direct.usable():
                return True
            try:
                self._direct.close()
            except Exception:
                pass
            self._direct = None
            self.true_position = False
        try:
            self._direct = maker.create()
        except Exception:
            log.debug("audio: sound server output failed", exc_info=True)
            self._direct = None
        if self._direct is None:
            return False
        self._direct.set_volume(self._volume)
        self.true_position = True
        if self._announced_device != route:
            log.info("audio: output through %s — %d Hz, %d ch; the picture "
                     "follows the sound actually being heard",
                     route, _RATE, _CHANNELS)
            self._announced_device = route
        return True

    def _create_sink(self):
        """(Re)create the audio sink against the current default output device.

        Done at startup and again lazily before playback if the sink is
        missing or in an error state - which happens when the audio device
        wasn't ready at launch (another app held it, or PulseAudio/PipeWire was
        mid-switch).  Previously such a sink stayed dead and silent for the
        whole session with no way back but restarting the app; rebuilding it on
        demand recovers automatically.  Returns True if a usable sink exists.
        """
        if not (_HAVE_AV and _HAVE_QT_AUDIO):
            log.warning("audio: unavailable (PyAV=%s, Qt multimedia=%s)",
                        _HAVE_AV, _HAVE_QT_AUDIO)
            return False
        # Tear down any existing (possibly dead) sink first.
        if self._sink is not None:
            try:
                self._sink.stop()
            except Exception:
                pass
        self._sink = None
        self._src = None
        try:
            device = QMediaDevices.defaultAudioOutput()
            if device is None or device.isNull():
                self.available = False
                log.warning(
                    "audio: no default output device found - sound is off. "
                    "If a device is connected, it may not have been ready at "
                    "startup; playback will retry when you press play.")
                return False
            self._sink = QAudioSink(device, self._fmt)
            self._sink.setVolume(self._volume)
            try:
                self._sink.setBufferSize(_RATE * _FRAME_BYTES // 4)
            except Exception:
                pass
            self._src = _AudioSource(self._buffer)
            self._src.open(QIODevice.OpenModeFlag.ReadOnly)
            self.available = True
            try:
                dev_name = device.description()
            except Exception:
                dev_name = "?"
            if dev_name != self._announced_device:
                log.info("audio: output device ready (%s) — %d Hz, %d ch",
                         dev_name, _RATE, _CHANNELS)
                self._announced_device = dev_name
            else:
                # Same device as last time: the sink was simply rebuilt, which
                # happens on any play where it had gone into an error state.
                log_verbose(
                    log,
                    "audio: output device rebuilt (%s) — %d Hz, %d ch",
                    dev_name, _RATE, _CHANNELS,
                )

            return True
        except Exception as exc:
            self.available = False
            self._sink = None
            self._src = None
            log.warning("audio: could not open output device (%s) - sound is "
                        "off; will retry on play", exc)
            return False

    def _sink_error(self):
        """The sink's current error, or None when there is no sink at all."""
        if self._sink is None:
            return None
        try:
            return self._sink.error()
        except Exception:
            # Can't tell - report no error rather than thrash the device.
            return QAudio.Error.NoError

    def _sink_usable(self, err):
        """Whether a sink reporting `err` is worth keeping.

        Underrun is not a fault.  The buffer running dry is what happens at
        the end of every playback, and Qt keeps reporting it until the sink is
        started again - so counting it as an error rebuilt the device before
        every single play.

        Compared both by equality and by numeric value.  `error()` can hand
        back an enum member or a plain int depending on the PySide6 build, and
        those never compare equal to each other; note also that `int()` on a
        PySide6 enum member raises, so the value has to come from `.value`.
        Anything unrecognisable counts as unusable, so the device is rebuilt -
        the same as before this check existed.
        """
        if err is None:
            return False

        def numeric(value):
            value = getattr(value, "value", value)
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        err_value = numeric(err)

        for good in (QAudio.Error.NoError, QAudio.Error.UnderrunError):
            if err == good:
                return True
            good_value = numeric(good)
            if err_value is not None and err_value == good_value:
                return True

        return False

    # -- source ----------------------------------------------------------

    def set_source(self, path):
        """Point at a file (playback starts later, on play_from).  Playback
        goes back to the first audio track."""
        self.clear()
        self._source = path or None
        self._audio_track = 0
        self.tracks = {"video": [], "audio": []}
        self._measure_start_delay(describe=True)

    def audio_track(self):
        return self._audio_track

    def set_audio_track(self, n):
        """Play the n-th audio track from now on.  The caller restarts
        playback if it is running (play_from), as after a seek."""
        n = int(n)
        if n == self._audio_track or not (0 <= n < len(self.tracks["audio"])):
            return False
        self._audio_track = n
        self._measure_start_delay()
        return True

    def _measure_start_delay(self, describe=False):
        """The chosen audio track's start against the video's - see
        _av_start_delay.  Measured per track: an audio-description track
        can start at a different time from the main one."""
        self._av_start_delay = 0.0
        if self._source and _HAVE_AV:
            try:
                container = av.open(self._source)
                try:
                    if describe:
                        self.tracks = describe_streams(container)
                    v = _nth_stream(container, "video", 0)
                    a = _nth_stream(container, "audio", 0)
                    chosen = _nth_stream(container, "audio", self._audio_track)
                    if v is not None and a is not None:
                        v_start = (v.start_time or 0) * float(
                            v.time_base or 0
                        )
                        a_start = (a.start_time or 0) * float(
                            a.time_base or 0
                        )
                        self._av_start_delay = v_start - a_start
                        # The broadcast audio/video offset is always small (well
                        # under a second to a couple of seconds).  Some files -
                        # notably Blu-ray MKVs that carry a large first-frame
                        # timecode - report a huge video start_time, which would
                        # otherwise push the audio seek far past the end of the
                        # file so nothing decodes and playback is silent.  Ignore
                        # any implausibly large value and play from the start.
                        if abs(self._av_start_delay) > 10.0:
                            self._av_start_delay = 0.0
                        # Another track: the main track's delay plus where
                        # it starts against that one.  Two audio tracks of
                        # one recording share a clock, so their difference
                        # is real even when it is large - an audio-
                        # description track can begin minutes in - and must
                        # not meet the 10 s guard above, which is for a
                        # video start time that cannot be trusted.
                        if chosen is not None and chosen is not a:
                            c_start = (chosen.start_time or 0) * float(
                                chosen.time_base or 0
                            )
                            self._av_start_delay += a_start - c_start
                finally:
                    container.close()
            except Exception:
                self._av_start_delay = 0.0

    def clear(self):
        self._halt()
        self._source = None

    # -- transport -------------------------------------------------------

    def play_from(self, seconds):
        """Seek to `seconds` and get the sound from there ready.

        The output is not opened here: playing_for(), called on every
        playback tick, opens it once there is sound to play, and tells the
        picture when to start.
        """
        if not self._source or not (_HAVE_AV and _HAVE_QT_AUDIO):
            return
        self._delay_asked = False

        if self._direct is not None and not self._open_direct():
            log.warning("audio: the direct sound output stopped working - "
                        "playing through Qt instead")
        # If the sink failed to come up at launch (device not ready) or has
        # since gone into an error state, rebuild it now - the device is very
        # likely available by the time the user actually presses play.  This is
        # what lets audio recover without restarting the whole app.
        #
        # The error is read once and reused for the log: reading it twice
        # reported "sink unusable (error=NoError)", which cannot both be true
        # and made the log useless for working out what was wrong.
        err = self._sink_error()

        if self._direct is not None:
            pass
        elif not self._sink_usable(err):
            log_verbose(
                log,
                "audio: sink unusable (error=%r, type=%s) - rebuilding",
                err,
                type(err).__name__,
            )
            self._create_sink()
        if self._direct is None and (not self.available or self._sink is None
                                    or self._src is None):
            return

        self._halt()

        self._play_start = max(0.0, float(seconds))

        # Seek the audio relative to its OWN stream start: the requested
        # position is on the video timeline, so shift it by the video/audio
        # start-time difference to land on the matching sound.
        # Negative before the chosen track begins: _DecodeThread pads that
        # with silence.
        decode_from = float(seconds) + self._av_start_delay

        # Verbose only: this fires on every play, including each nudge of the
        # playhead during scrubbing.
        log_verbose(
            log,
            "audio: play_from seconds=%.2f av_start_delay=%.3f decode_from=%.2f",
            float(seconds), self._av_start_delay, decode_from,
        )

        # A buffer of its own for each play.  A decoder that outlives
        # _halt()'s wait (a slow drive) would otherwise add sound from the
        # old position to the new play's, which would count as ready.
        self._buffer = _PcmBuffer()
        if self._src is not None:
            self._src.set_buffer(self._buffer)

        self._decoder = _DecodeThread(self._buffer, self._source, decode_from,
                                      self._audio_track)
        self._decoder.start()

        self._asked_at = time.perf_counter()
        self._released_at = None
        self._dropped = 0
        self._pending = True

    def playing_for(self):
        """Seconds of sound played since play_from(), or None while the
        picture should wait for it.

        Call on every playback tick, not only while waiting: it also opens
        an output whose sound was too slow for the picture to wait for.
        0.0 means there is nothing to wait for - no sound here, or it is
        taking too long.
        """
        now = time.perf_counter()
        if self._pending:
            self._open_when_ready(now)
        if self._pending:
            if self._released_at is None:
                if now - self._asked_at < _START_WAIT:
                    return None
                self._released_at = now
                log_verbose(log, "audio: not ready after %.1fs - the picture "
                            "starts without it", _START_WAIT)
            return 0.0
        if not self._active:
            return 0.0
        if self._direct is not None:
            return self._direct_playing_for(now)
        if self._sink is None:
            return 0.0
        try:
            played = self._sink.processedUSecs() / 1_000_000.0
        except Exception:
            return 0.0
        # processedUSecs is what the sound server has taken, not what has
        # been heard: the device's own delay comes after it.  Taking it off
        # holds the picture back by that much, as mpv does - without it the
        # sound was filmed about 105 ms behind mpv's (2026-12-01).
        delay = self.output_delay.seconds if self.allow_output_delay else 0.0
        if (self.allow_output_delay and not self._delay_asked
                and played > 0.5):
            self._delay_asked = True
            self.output_delay.refresh()
        played -= delay
        # Opened, but nothing heard yet.  Not for ever: an output that never
        # reports progress must not hold the picture.
        if played <= 0.0 and now - self._opened_at < 0.5 + delay:
            return None
        return max(0.0, played)

    def _direct_playing_for(self, now):
        """playing_for() through the sound server: its own position of the
        sound being heard, so the device's delay and the server's queue are
        already allowed for - and measured afresh on every Play."""
        pulse = self._direct
        if pulse.failed():
            return 0.0
        played = pulse.position(include_device=self.allow_output_delay)
        if played is not None and played > 0.5 and not self._delay_asked:
            self._delay_asked = True
            self._log_delays()
        if played is None or played <= 0.0:
            # Opened, nothing heard yet.  Not for ever.
            if now - self._opened_at < 1.0:
                return None
            return 0.0
        # Sound that joined late (the picture went on without it) begins
        # with what the picture had already passed dropped, so the stream's
        # own position starts that far into the Play.  Without this the
        # picture, following the sound, was eased BACK by the whole wait -
        # a second or more after a long jump on a Blu-ray, closing at a
        # tenth of a second a second (2026-12-10).
        if self._released_at is not None:
            played += self._dropped / (_RATE * _FRAME_BYTES)
        return played

    def _log_delays(self):
        d = self._direct.delays()
        if d is None:
            return
        queued, device = d
        # The device part at INFO when it changes; the whole, which varies
        # a little every Play, only in the verbose log.
        if round(device * 1000) != self._delay_logged:
            self._delay_logged = round(device * 1000)
            log.info("Sound output delay: %d ms in the sound device (as the "
                     "sound system reports it); the picture follows the "
                     "sound actually being heard.", self._delay_logged)
        log_verbose(log, "audio: heard %.0f ms after it is handed over "
                    "(%.0f queued + %.0f in the device)",
                    (queued + device) * 1000, queued * 1000, device * 1000)

    def _last_device_delay(self):
        """The device delay to allow for when the sound joins late."""
        if not self.allow_output_delay:
            return 0.0
        if self._direct is not None:
            return (self._delay_logged or 0) / 1000.0
        return self.output_delay.seconds

    def _open_when_ready(self, now):
        """Open the output if enough sound is decoded (or all there is)."""
        finished = self._decoder is None or not self._decoder.is_alive()

        if self._released_at is not None:
            # The picture has gone on without the sound: drop what it has
            # already passed, so the sound comes in where the picture is.
            # Plus the device's delay: sound joining now is heard that much
            # later, so it must start that much further on to meet the
            # picture.
            delay = self._last_device_delay()
            passed = (int((now - self._released_at + delay) * _RATE)
                      * _FRAME_BYTES)
            if passed > self._dropped:
                self._dropped += len(
                    self._buffer.read(passed - self._dropped))
            if passed > self._dropped and not finished:
                return

        size = self._buffer.size()
        if size < _PREFILL_BYTES and not finished:
            return
        self._pending = False
        if size == 0:
            return                      # nothing to play from here

        try:
            if self._direct is not None:
                if not self._direct.start(self._buffer):
                    return
            else:
                if not self._src.isOpen():
                    self._src.open(QIODevice.OpenModeFlag.ReadOnly)
                self._sink.start(self._src)        # pull mode
            self._opened_at = now
            self._active = True
        except Exception:
            log.debug("audio: could not start the output", exc_info=True)

    def pause(self):
        # Resume is always a fresh play_from with an explicit position, so a
        # full stop here keeps the state simple.
        self._halt()

    def stop(self):
        self._halt()

    # -- volume ----------------------------------------------------------

    def set_volume(self, vol01):
        self._volume = max(0.0, min(1.0, float(vol01)))
        if self._direct is not None:
            self._direct.set_volume(self._volume)
        if self._sink is not None:
            try:
                self._sink.setVolume(self._volume)
            except Exception:
                pass

    def volume(self):
        return self._volume

    # -- internals -------------------------------------------------------

    def _halt(self):
        self._active = False
        self._pending = False

        if self._decoder is not None:
            self._decoder.stop()
            self._decoder.join(timeout=0.5)
            self._decoder = None

        if self._direct is not None:
            try:
                self._direct.stop()
            except Exception:
                log.debug("audio: stopping the sound server stream failed",
                          exc_info=True)

        if self._sink is not None:
            try:
                self._sink.stop()
            except Exception:
                pass

        self._buffer.clear()
