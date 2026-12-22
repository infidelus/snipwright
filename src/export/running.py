"""Running ffmpeg and mkvmerge for a save: errors, cancelling and progress.

The lowest layer of the exporter - it imports nothing else from this package,
so every other module here can use it.  Moved out of exporter.py, unchanged,
in 2.20.10, with audio_checks.py, mkvmerge.py and chapters.py; _safe_remove
followed in 2.20.17.
"""

import os
import subprocess
import time

from utils.proc import popen_progress, read_stderr, run_quick


class ExportError(Exception):
    pass


class _Cancelled(Exception):
    """Raised when the user aborts an export, so the run unwinds promptly and
    the caller can clean up partial files instead of finishing the job."""


# Callers outside this module need to tell an abort apart from a failure - the
# batch runner logged a cancelled job as a crash, complete with traceback,
# because all it could catch was Exception.  Same class, public name.
ExportCancelled = _Cancelled


def _run_cancellable(cmd, cancel_cb=None):
    """Run a subprocess like ``subprocess.run(..., capture_output=True)`` but
    abortable: while it runs we poll ``cancel_cb`` a few times a second, and if
    it turns true we kill the process and raise ``_Cancelled``.  stderr is
    captured via a temp file so a chatty ffmpeg can't dead-lock on a full pipe.
    With no ``cancel_cb`` it's a plain blocking run.

    Here and wherever a save reads a helper's messages, ``errors="replace"``:
    ffmpeg can repeat text from a file exactly as stored, and text in an
    older encoding ("Café" in Latin-1) is not valid UTF-8, which a strict
    read turns into UnicodeDecodeError.  A precaution here: the saves ask
    ffmpeg for errors only, so none is known to have failed this way.
    Chalkline's reader did (dev/scripts/odd-title-test.py)."""
    if cancel_cb is None:
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    import tempfile
    with tempfile.TemporaryFile(mode="w+", errors="replace") as errf:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=errf, text=True, errors="replace"
        )
        while proc.poll() is None:
            if cancel_cb():
                proc.kill()
                proc.wait()
                raise _Cancelled()
            time.sleep(0.15)
        errf.seek(0)
        err = errf.read()
    return subprocess.CompletedProcess(cmd, proc.returncode, "", err)


# Broadcast audio description tracks are sparse - they carry nothing during
# continuity, advert breaks or silent passages.  A cut that starts in one of
# those gaps has no AD packet for the first several seconds, and a default
# probe gives up before reaching one: the track then reads as "0 channels,
# 0 Hz" and any mux that maps it fails with "sample rate not set".
#
# _usable_audio_tracks already probes the SOURCE deeply for exactly this
# reason (a Film4 mono AD track).  The commands that read the CUT never got
# the same treatment, which is why a scene starting a second before an advert
# break could fail the whole export.  The window is wider here than for the
# source because a cut can begin anywhere in a programme.
DEEP_PROBE = ["-analyzeduration", "120M", "-probesize", "200M"]


def _aspect_dar(aspect):
    """The display ratio string mkvmerge/ffmpeg want for an aspect override, or
    None for 'source'/unknown."""
    return {"4:3": "4/3", "16:9": "16/9"}.get(aspect)


def _is_matroska(path):
    """True for a Matroska file, judged by its name as the cut writes it."""
    return str(path).lower().endswith((".mkv", ".mka", ".mks", ".webm"))


class _ProcResult:
    """Just enough of subprocess.CompletedProcess for the callers here."""

    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _run_ffmpeg_with_progress(cmd, total_seconds, progress_cb, phase,
                              cancel_cb=None):
    """Run ffmpeg, turning its -progress output into percentages."""
    proc, err_file = popen_progress(cmd)
    try:
        for line in proc.stdout:
            if cancel_cb is not None and cancel_cb():
                proc.kill()
                proc.wait()
                raise _Cancelled()
            line = line.strip()
            if not line.startswith("out_time="):
                continue
            stamp = line.split("=", 1)[1].strip()
            try:
                h, m, sec = stamp.split(":")
                done = int(h) * 3600 + int(m) * 60 + float(sec)
            except ValueError:
                continue
            progress_cb({
                "percent": max(1, min(99, int(done / total_seconds * 100))),
                "phase": phase,
                "scene": 1,
                "total_scenes": 1,
            })
        err = read_stderr(err_file)
    finally:
        proc.wait()
    return _ProcResult(proc.returncode, "", err or "")


def _container_seconds(path):
    """Container duration in seconds (0.0 if it can't be read)."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, errors="replace",
        ).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def _safe_remove(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
