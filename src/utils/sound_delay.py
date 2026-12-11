"""The sound device's own delay, as the sound server reports it (Linux).

Snipwright's picture waits until the sound output says it has started
playing (AudioController.playing_for), but that only covers the sound
reaching the sound server.  After that it still passes through the
server's processing block and the device's buffer before it is heard.
Players such as mpv ask the server for this delay and hold the picture
back by it; Qt's QAudioSink has no way to report it.

How it is read, and why this way (2.19.0):

- PipeWire: the default output's current block size (QUANT and RATE in
  `pw-top`) plus the safety margin kept ahead of the device (the node's
  api.alsa.headroom in `pw-dump`).  On his PC, a USB speaker: 2048 + 512
  samples at 48 kHz = 53 ms while his music player was open (it asks for a
  large block, and PipeWire runs everyone at the largest asked for) -
  exactly what PipeWire's own pulse server reports to a pulse client as
  that stream's device delay.
- PulseAudio without PipeWire: the default sink's "Latency" in `pactl`.

Both are only looked at, never joined.  The first version opened a silent
pulse stream of its own and read its timing - and that stream, asking for
a small buffer, made PipeWire shrink the block for everyone while it ran:
it measured 16 ms instead of 53, and moved the sound it was measuring by
40-75 ms in the sync test.  A reading taken while nothing is playing is
useless too (the device is asleep, block 0), so it is read while
Snipwright's own sound plays, and the last good figure is kept.

Linux only.  Anything that cannot be read gives None, and playback then
behaves exactly as before.  Read on a background thread, so it never holds
up Play.
"""

import json
import logging
import shutil
import subprocess
import sys
import threading

log = logging.getLogger("snipwright")

# A reading above this is not believed: no ordinary output is this slow,
# and holding the picture back by a wrong large figure is worse than not
# at all.
_MAX_DELAY = 0.5

_TIMEOUT = 3.0


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=_TIMEOUT, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _default_sink():
    return _run(["pactl", "get-default-sink"]).strip()


def _on_pipewire():
    return "PipeWire" in _run(["pactl", "info"])


def _pipewire_delay(sink):
    """Block size plus headroom of `sink`, in seconds, or None."""
    quant = rate = None
    # Two snapshots: the first can be all zeros while pw-top starts.
    for line in _run(["pw-top", "-b", "-n", "2"]).splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[-1] == sink and parts[0] == "R":
            try:
                quant, rate = int(parts[2]), int(parts[3])
            except ValueError:
                pass
    if not quant or not rate:
        return None                     # not running: nothing to read
    headroom = 0
    try:
        for obj in json.loads(_run(["pw-dump"]) or "[]"):
            props = (obj.get("info") or {}).get("props") or {}
            if props.get("node.name") == sink:
                headroom = int(props.get("api.alsa.headroom", 0) or 0)
                break
    except (ValueError, TypeError):
        pass
    return (quant + headroom) / rate


def _pulseaudio_delay(sink):
    """The sink's reported latency, in seconds, or None."""
    current = None
    for line in _run(["pactl", "list", "sinks"]).splitlines():
        line = line.strip()
        if line.startswith("Name:"):
            current = line.split(":", 1)[1].strip()
        elif current == sink and line.startswith("Latency:"):
            try:
                usec = int(line.split()[1])
            except (IndexError, ValueError):
                return None
            return usec / 1_000_000.0 if usec else None
    return None


_tools = None


def available():
    """Whether the delay can be asked for on this system at all."""
    global _tools
    if _tools is None:
        _tools = (sys.platform.startswith("linux")
                  and shutil.which("pactl") is not None)
    return _tools


def measure():
    """The default output's delay in seconds, or None if it cannot be read."""
    if not available():
        return None
    try:
        sink = _default_sink()
        if not sink:
            return None
        if _on_pipewire():
            if shutil.which("pw-top") is None:
                return None
            value = _pipewire_delay(sink)
        else:
            value = _pulseaudio_delay(sink)
        if value is None or not 0 < value <= _MAX_DELAY:
            return None
        return value
    except Exception:
        log.debug("Output delay: could not be read", exc_info=True)
        return None


class OutputDelay:
    """The last reading of the output's delay, refreshed in the background.

    `seconds` is 0.0 until a reading arrives, or if none can be had, so
    callers can always add it.  refresh() starts a new reading unless one
    is already running.  The figure changes with what else is playing (a
    music player can double PipeWire's block size), so the audio controller
    asks again once its own sound is under way on every Play - the reading
    then describes the output as it is actually running.
    """

    def __init__(self):
        self.seconds = 0.0
        self._running = False
        self._lock = threading.Lock()
        self._logged = None

    def refresh(self):
        if not available():
            return
        with self._lock:
            if self._running:
                return
            self._running = True
        threading.Thread(target=self._run, name="output-delay",
                         daemon=True).start()

    def _run(self):
        try:
            value = measure()
            if value is None:
                # Not playing, or not readable: keep the last good figure.
                return
            self.seconds = value
            # Logged when it changes, not on every Play.
            shown = round(value * 1000)
            if shown != self._logged:
                self._logged = shown
                log.info("Sound output delay: %d ms (reported by the sound "
                         "server); the picture is held back by that much.",
                         shown)
        finally:
            with self._lock:
                self._running = False
