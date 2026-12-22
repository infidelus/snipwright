"""Finding mkvmerge, and what it can and cannot see in a file."""

import json
import logging
import os
import shutil
import subprocess

from utils.proc import run_quick

logger = logging.getLogger(__name__)


# mkvmerge has the same blind spot as ffmpeg (DEEP_PROBE in running.py says
# what), with its own limit: by default it probes
# 0.3% of a file to find tracks, so a sparse audio description track whose
# first packet is half a minute in simply is not seen, and the .mkv comes out
# missing an audio track with no warning from either tool.
MKVMERGE_PROBE = ["--probe-range-percentage", "100"]


def _mkvmerge_exe():
    """Resolve the mkvmerge executable.

    Prefer the path the user set in Settings; if that's blank or missing, fall
    back to whatever is found on PATH.  Returns None if neither is available, in
    which case the MKV export uses the ffmpeg fallback.
    """
    try:
        from config.loader import ensure_config
        configured = (
            ensure_config().get("paths", {}).get("mkvmerge_binary", "") or ""
        ).strip()
    except Exception:
        configured = ""
    if configured:
        if os.path.isfile(configured) and os.access(configured, os.X_OK):
            return configured
        logger.warning(
            "Configured mkvmerge path '%s' is missing or not executable; "
            "falling back to PATH.", configured,
        )
    return shutil.which("mkvmerge")


def _have_mkvmerge():
    """True if an mkvmerge executable is available (configured or on PATH)."""
    return _mkvmerge_exe() is not None


def _mkvpropedit_exe():
    """mkvpropedit, from beside the mkvmerge in use or else on PATH."""
    exe = _mkvmerge_exe()
    if exe:
        name = "mkvpropedit" + (".exe" if exe.lower().endswith(".exe") else "")
        beside = os.path.join(os.path.dirname(exe), name)
        if os.path.isfile(beside):
            return beside
    return shutil.which("mkvpropedit")


def _mkvmerge_video_track_id(exe, ts_path):
    """The first video track's id as mkvmerge sees it (needed to target
    --aspect-ratio).  Falls back to 0 - the usual id for a single-video .ts -
    on any failure."""
    try:
        out = run_quick(
            [exe, *MKVMERGE_PROBE, "-J", ts_path], capture_output=True, text=True, errors="replace",
        ).stdout
        data = json.loads(out)
        for t in data.get("tracks", []):
            if t.get("type") == "video":
                return t.get("id", 0)
    except Exception:
        pass
    return 0


# Audio mkvmerge cannot read from an MPEG-TS - it identifies the .ts
# without the track and leaves it out of the .mkv without an error.  Opus
# (YouTube's audio) is the one met so far (2026-10-17).  Named rather than
# found by comparing track counts: mkvmerge also under-reports broadcast
# audio-description tracks whose header has not been parsed yet (most of
# the corpus's raw recordings), and those it does carry through a cut.
MKVMERGE_TS_UNREADABLE = ("opus",)


def _mkvmerge_sees_video(exe, ts_path):
    """False only when mkvmerge reads the cut and finds no video track in it.

    Any failure to ask counts as True, so a probe that cannot run never
    changes which tool builds the .mkv.
    """
    try:
        out = run_quick(
            [exe, *MKVMERGE_PROBE, "-J", ts_path], capture_output=True, text=True, errors="replace",
        ).stdout
        tracks = json.loads(out).get("tracks", [])
    except Exception:
        return True
    return any(t.get("type") == "video" for t in tracks)


def _mkvmerge_missing_audio(exe, ts_path):
    """Codec names of the cut's audio tracks mkvmerge would not read."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_name", "-of", "csv=p=0", ts_path],
            capture_output=True, text=True, errors="replace", timeout=60).stdout
    except Exception:
        return []
    probed = [l.strip().lower() for l in out.splitlines() if l.strip()]
    return sorted({p for p in probed if p in MKVMERGE_TS_UNREADABLE})


def _mkvmerge_subtitle_track_ids(exe, path):
    """Every subtitle track's id as mkvmerge sees it, or [] on any failure."""
    try:
        data = json.loads(run_quick(
            [exe, *MKVMERGE_PROBE, "-J", path], capture_output=True, text=True, errors="replace",
        ).stdout)
        return [t.get("id") for t in data.get("tracks", [])
                if t.get("type") == "subtitles" and t.get("id") is not None]
    except Exception:
        return []
