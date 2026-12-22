"""Pixel cropping for letterboxed recordings.

Cropping the black bars off a recording is the one export that can't be done by
stream copy - the bars are baked into the pixels, so the video has to be
re-encoded.  This module is therefore deliberately separate from the lossless
smart-cut path: it runs only when a profile asks for a crop, and re-encodes the
already-cut output with the bars removed.

The encode recipe mirrors what VideoReDo does for the same job: H.264 via
libx264, a single pass at the source's own bitrate (predictable size, minimal
visible loss), a one-second GOP and 4:2:0 - so the result sits where a VRD user
would expect it to.  Audio and subtitles are copied straight through.

ffmpeg/ffprobe are expected on the PATH, as elsewhere in the exporter.
"""

import logging
import os
import re
import subprocess

from media.pixfmt import for_output as pixfmt_for_output

from utils.proc import run_cancellable, run_quick
from export.mp4_clock import mp4_clock_args
from export.sub_flags import subtitle_flags

log = logging.getLogger("snipwright")

_CROP_RE = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")
_DEFAULT_KBPS = 8000          # fallback target when the source bitrate is unknown
_DEFAULT_FPS = 25.0


def _run(cmd, cancel_cb=None):
    """Run ffmpeg/ffprobe, returning the CompletedProcess.

    stderr is captured (ffmpeg's filters and progress go there).  A long encode
    is polled so a cancel request can terminate it promptly.  Both streams are
    captured to temporary files rather than pipes: polling without reading a
    pipe deadlocks as soon as the process fills it - see utils/proc.py.
    """
    return run_cancellable(cmd, cancel_cb)


def _probe(path, entries, stream=False):
    """Return ffprobe's value(s) for ``entries`` as a list of strings."""
    scope = "stream=%s" % entries if stream else "format=%s" % entries
    cmd = [
        "ffprobe", "-hide_banner", "-loglevel", "error",
        "-select_streams", "v:0", "-show_entries", scope,
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ]
    try:
        out = run_quick(cmd, capture_output=True, text=True, errors="replace").stdout
        return [ln.strip() for ln in out.splitlines() if ln.strip()]
    except Exception:
        return []


def source_dimensions(path):
    """(width, height) of the first video stream, or (0, 0)."""
    vals = _probe(path, "width,height", stream=True)
    try:
        return int(vals[0]), int(vals[1])
    except (IndexError, ValueError):
        return 0, 0


def _ratio(text):
    """Parse an ffprobe aspect ratio ("64:45" or "16/9") to a float, 0.0 when
    it can't be read or is degenerate ("0:1", "N/A")."""
    try:
        num, den = str(text).replace("/", ":").split(":")
        num, den = float(num), float(den)
        return num / den if num > 0 and den > 0 else 0.0
    except (ValueError, AttributeError):
        return 0.0


def source_sar(path):
    """Sample (pixel) aspect ratio of the first video stream, as a float.

    Broadcast SD is anamorphic - stored as 720x576 but displayed 16:9 - so its
    pixels aren't square.  Falls back to deriving the value from the declared
    display aspect ratio, and to 1.0 (square pixels) when nothing is declared.
    """
    vals = _probe(path, "sample_aspect_ratio", stream=True)
    sar = _ratio(vals[0]) if vals else 0.0
    if sar > 0:
        return sar
    vals = _probe(path, "display_aspect_ratio", stream=True)
    dar = _ratio(vals[0]) if vals else 0.0
    if dar > 0:
        width, height = source_dimensions(path)
        if width and height:
            return dar * height / width
    return 1.0


def source_fps(path):
    """Frame rate as a float, defaulting to 25.0 when it can't be read."""
    vals = _probe(path, "r_frame_rate", stream=True)
    try:
        num, den = vals[0].split("/")
        fps = float(num) / float(den)
        return fps if fps > 0 else _DEFAULT_FPS
    except (IndexError, ValueError, ZeroDivisionError):
        return _DEFAULT_FPS


def source_codec(path):
    """The first video stream's codec name, or "" if it can't be read.

    Used so a crop keeps whatever codec the recording already used, rather than
    quietly converting an HEVC source to H.264 just because the profile did not
    explicitly ask for HEVC.
    """
    vals = _probe(path, "codec_name", stream=True)
    return vals[0].strip().lower() if vals else ""


def _video_streams(path):
    """How many video streams ``path`` has, a cover picture included."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v",
             "-show_entries", "stream=index", "-of", "csv=p=0", path],
            capture_output=True, text=True, errors="replace", timeout=60,
        ).stdout
    except Exception:
        return 1
    return max(1, len([l for l in out.splitlines() if l.strip()]))


def source_field_order(path):
    """Scan type of the first video stream.

    Returns "tt" (top field first), "bb" (bottom field first), "progressive", or
    "" when it can't be read.  Used to keep an interlaced source interlaced and a
    progressive one progressive, so the crop never changes the scan type.
    """
    vals = _probe(path, "field_order", stream=True)
    fo = vals[0].strip().lower() if vals else ""
    if fo in ("tt", "tb"):
        return "tt"
    if fo in ("bb", "bt"):
        return "bb"
    if fo == "progressive":
        return "progressive"
    return ""


def source_duration(path):
    """Duration in seconds, or 0.0 when unknown."""
    vals = _probe(path, "duration")
    try:
        return float(vals[0])
    except (IndexError, ValueError):
        return 0.0


def _audio_kbps(path):
    """Combined declared bitrate of the audio streams, in kbps (0 if unknown)."""
    cmd = [
        "ffprobe", "-hide_banner", "-loglevel", "error",
        "-select_streams", "a", "-show_entries", "stream=bit_rate",
        "-of", "default=noprint_wrappers=1:nokey=1", path,
    ]
    try:
        out = run_quick(cmd, capture_output=True, text=True, errors="replace").stdout
    except Exception:
        return 0
    total = 0
    for line in out.splitlines():
        try:
            total += int(line.strip())
        except ValueError:
            pass
    return total // 1000


def target_cap_kbps(path):
    """Bitrate ceiling for the crop re-encode: the source video's own budget.

    The video stream's own bitrate is often unreadable (notably broadcast .ts and
    .mkv), so instead we take the container's total bitrate - which is reliable -
    and subtract the audio.  This is used only as a *ceiling*: the encode is
    quality-driven (CRF) and on an inefficient source lands well below it, so the
    cropped file ends up no larger than the source and usually smaller.
    """
    total = 0
    vals = _probe(path, "bit_rate")          # format (container) bitrate
    try:
        total = int(vals[0]) // 1000
    except (IndexError, ValueError):
        total = 0
    if total <= 0:
        size = _probe(path, "size")
        dur = source_duration(path)
        try:
            total = int((int(size[0]) * 8) / dur / 1000)
        except (IndexError, ValueError, ZeroDivisionError):
            total = _DEFAULT_KBPS
    cap = total - _audio_kbps(path)
    return max(500, cap)


def _even(n):
    """Round down to the nearest even number (4:2:0 needs even dimensions)."""
    n = int(n)
    return n - (n % 2)


def even_rect(src_w, src_h, top, bottom, left, right, interlaced=False):
    """Turn edge crop amounts into an ffmpeg crop rectangle (w, h, x, y).

    Values are forced even and clamped inside the frame; if the crop would leave
    nothing, returns the full frame unchanged.  For an interlaced source the
    height is kept a multiple of 4 (and the top offset even) so field parity is
    preserved through the crop.
    """
    top, bottom = max(0, _even(top)), max(0, _even(bottom))
    left, right = max(0, _even(left)), max(0, _even(right))
    w = _even(src_w - left - right)
    h = src_h - top - bottom
    if interlaced:
        h = h - (h % 4)                     # multiple of 4 for interlaced
    else:
        h = _even(h)
    if w <= 0 or h <= 0:
        full_h = src_h - (src_h % 4) if interlaced else _even(src_h)
        return _even(src_w), full_h, 0, 0
    return w, h, left, top


def fit_size(src_w, src_h, sar, box):
    """The (width, height) a picture comes out at when fitted inside ``box``.

    ``src_w`` x ``src_h`` is the stored picture (after any crop) and ``sar`` its
    pixel aspect as a float.  The fit is by the DISPLAYED shape - an anamorphic
    720x576 16:9 recording is treated as the 1024x576 picture it plays as - and
    the result has square pixels, so it plays at the same shape however it is
    scaled.  It is exact rather than a ceiling: a smaller picture is enlarged
    to fill the box, which is what the user asked for by choosing a size.

    Both dimensions are rounded to even numbers, which 4:2:0 video needs.
    Returns ``None`` when the size cannot be worked out.
    """
    try:
        box_w, box_h = int(box[0]), int(box[1])
        sar = float(sar) if sar and float(sar) > 0 else 1.0
    except (TypeError, ValueError, IndexError):
        return None
    if src_w <= 0 or src_h <= 0 or box_w <= 0 or box_h <= 0:
        return None
    display_w = src_w * sar
    factor = min(box_w / display_w, box_h / float(src_h))
    out_w = max(2, int(round(display_w * factor / 2.0)) * 2)
    out_h = max(2, int(round(src_h * factor / 2.0)) * 2)
    return min(out_w, box_w - box_w % 2), min(out_h, box_h - box_h % 2)


def detect_crop(path, src_w=0, src_h=0, samples=8):
    """Auto-detect the black-bar crop with ffmpeg's ``cropdetect``.

    Samples several points across the file - cropdetect converges on the
    smallest bars (largest picture) it sees within each window - then takes the
    most common result across windows, so a single dark or full-frame scene
    can't skew it.  Returns ``(top, bottom, left, right)`` in pixels, or
    ``(0, 0, 0, 0)`` if nothing was detected.
    """
    if not src_w or not src_h:
        src_w, src_h = source_dimensions(path)
    if not src_w or not src_h:
        return (0, 0, 0, 0)
    dur = source_duration(path)
    # Spread sample points across the middle 90% (skip intros/credits edges).
    if dur > 0:
        starts = [dur * (0.05 + 0.9 * i / max(1, samples - 1))
                  for i in range(samples)]
    else:
        starts = [0.0]

    found = {}
    for start in starts:
        cmd = ["ffmpeg", "-hide_banner", "-nostats",
               "-ss", "%.2f" % start, "-i", path,
               "-vf", "cropdetect=24:2:0", "-frames:v", "150",
               "-an", "-sn", "-f", "null", "-"]
        try:
            err = run_quick(cmd, capture_output=True, text=True, errors="replace").stderr
        except Exception:
            continue
        last = None
        for m in _CROP_RE.finditer(err):
            last = tuple(int(g) for g in m.groups())   # (w, h, x, y)
        if last:
            found[last] = found.get(last, 0) + 1

    if not found:
        # Seeking yielded nothing (an awkward or non-seekable file): fall back to
        # one bounded pass from the start rather than give up on the crop.
        cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", path,
               "-vf", "cropdetect=24:2:0", "-t", "90",
               "-an", "-sn", "-f", "null", "-"]
        try:
            err = run_quick(cmd, capture_output=True, text=True, errors="replace").stderr
            last = None
            for m in _CROP_RE.finditer(err):
                last = tuple(int(g) for g in m.groups())
            if last:
                found[last] = 1
        except Exception:
            pass

    if not found:
        return (0, 0, 0, 0)
    # Most common; ties broken towards the largest kept area (least cropping).
    best = sorted(found.items(), key=lambda kv: (kv[1], kv[0][0] * kv[0][1]))[-1][0]
    w, h, x, y = best
    top = y
    bottom = src_h - h - y
    left = x
    right = src_w - w - x
    return (max(0, top), max(0, bottom), max(0, left), max(0, right))


def _run_progress(cmd, total_seconds, progress_cb, cancel_cb):
    """Run ffmpeg with ``-progress`` on stdout, driving a percentage callback.

    Parses ffmpeg's machine-readable progress (``out_time_us``) against the known
    duration to report 0-100%.  Works with ``progress_cb`` None too (batch with
    no UI) - it just runs.  Returns True on success.
    """
    # stderr to a temp file, never a pipe (utils/proc.py) - and kept, so a
    # failed encode says why.  It went to /dev/null, and "Finishing re-encode
    # failed" arrived in the log with no reason (code scan, 2026-11-13).
    from utils.proc import popen_progress, read_stderr
    proc, err_file = popen_progress(cmd)
    cancelled = False
    last = -1
    try:
        for line in proc.stdout:
            if cancel_cb is not None:
                try:
                    if cancel_cb():
                        cancelled = True
                        proc.terminate()
                        break
                except Exception:
                    pass
            if (total_seconds > 0 and progress_cb is not None
                    and line.startswith("out_time_us=")):
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                pct = max(0.0, min(100.0, us / 1e6 / total_seconds * 100.0))
                if int(pct) != last:
                    last = int(pct)
                    progress_cb(pct)
    finally:
        proc.wait()
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
    err = read_stderr(err_file) or ""
    if proc.returncode != 0 and not cancelled:
        tail = [ln for ln in err.strip().splitlines() if ln.strip()][-5:]
        log.warning("Re-encode failed (ffmpeg rc=%s).", proc.returncode)
        for ln in tail or ["(no output from ffmpeg)"]:
            log.warning("  ffmpeg: %s", ln)
    return proc.returncode == 0


def crop_reencode(in_path, out_path, rect=None, *, cap_kbps, fps, sar=None,
                  scale=None, field_order="", codec="libx264", crf=None,
                  preset="faster", gop_seconds=None,
                  total_seconds=0.0, progress_cb=None, cancel_cb=None):
    """Re-encode ``in_path`` to ``out_path``, optionally cropping.

    ``rect`` is (w, h, x, y) from :func:`even_rect`, or ``None`` to re-encode
    the whole frame (used when the point of the pass is a codec change rather
    than a crop).  ``codec`` is "libx264" (default) or "libx265" for a smaller
    HEVC output.  The video is encoded at constant quality (CRF), capped at
    ``cap_kbps`` so it can never exceed the source's budget; audio and subtitles
    are copied.  ``sar`` optionally sets the output sample aspect ratio as
    ``(num, den)``.  ``scale`` is an output (width, height) from
    :func:`fit_size`, applied after the crop, or ``None`` to keep the size.

    ``field_order`` keeps H.264 output's scan type unchanged ("tt"/"bb" encode
    interlaced with that field order); HEVC output is always deinterlaced, since
    interlaced HEVC is poorly supported.  A resized picture is deinterlaced
    too, whatever the codec: scaling an interlaced frame vertically blends its
    two fields into each other, which shows as combing that no player can then
    undo.  ``total_seconds`` and ``progress_cb``
    drive a 0-100% progress report as the encode runs.  Returns True on success.
    """
    hevc = codec == "libx265"
    filters = []
    if rect:
        w, h, x, y = rect
        filters.append("crop=%d:%d:%d:%d" % (w, h, x, y))
    interlaced = field_order in ("tt", "bb")
    deinterlace = interlaced and (hevc or bool(scale))
    if deinterlace:
        # One output frame per input frame, so the frame rate - and with it
        # every timestamp, chapter and subtitle - stays as it was.
        filters.append("yadif")
    if scale:
        # Lanczos is sharper than ffmpeg's default (bicubic) in both
        # directions, which matters most when enlarging.  Square pixels
        # afterwards: fit_size() worked the size out from the displayed shape.
        filters.append("scale=%d:%d:flags=lanczos" % (scale[0], scale[1]))
        filters.append("setsar=1")
    elif sar:
        filters.append("setsar=%d/%d" % (sar[0], sar[1]))
    fps_i = max(1, int(round(fps)))
    if crf is None:
        crf = 24 if hevc else 20           # HEVC needs a touch less to match
    # Keyframe spacing.  I-frames are several times the size of the frames
    # between them and they reset the encoder's prediction chain, so how far
    # apart they sit has a real effect on the file size.  Snipwright used to pin
    # this at one second, which is broadcast practice and wasteful for a file
    # that is going to be played rather than re-cut.
    if gop_seconds is None or int(gop_seconds) <= 0:
        gop_seconds = 5 if hevc else 1
    keyint = max(1, int(round(fps_i * float(gop_seconds))))

    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-y",
        "-i", in_path, "-map", "0",
    ]
    if out_path.lower().endswith((".mp4", ".m4v", ".mov")):
        # An .mp4's chapters arrive as a data stream as well as chapters.
        # Copy both and the muxer writes a second chapter track beside the
        # one it makes from the chapters, so the data stream is left out.
        cmd += ["-map", "-0:d?"]
    # The video options name the programme's own stream, v:0.  An .mp4 can
    # carry a cover picture as a second video stream, and "-c:v" would
    # encode it as a one-frame HEVC video instead of copying it.  With only
    # the one video stream, v:0 and v mean the same.
    if filters:
        cmd += ["-filter:v:0", ",".join(filters)]
    for n in range(1, _video_streams(in_path)):
        cmd += ["-c:v:%d" % n, "copy"]
    cmd += [
        "-c:v:0", codec, "-preset", preset,
        "-crf", str(crf),
        "-maxrate", "%dk" % cap_kbps,
        "-bufsize", "%dk" % (cap_kbps * 2),
        "-g", str(keyint), "-keyint_min", str(fps_i),
        # Keep whatever bit depth the source had; hard-coding yuv420p here
        # silently flattened 10-bit sources to 8-bit.
        "-pix_fmt:v:0", pixfmt_for_output(in_path, codec),
    ]
    if hevc:
        # hvc1 tagging keeps HEVC-in-MP4 playable in Apple/QuickTime; harmless
        # in other containers.
        cmd += ["-tag:v:0", "hvc1"]
    elif interlaced and not deinterlace:
        # H.264: keep interlaced sources interlaced, with the original order.
        cmd += ["-flags", "+ilme+ildct",
                "-x264-params", "tff=1" if field_order == "tt" else "bff=1"]
    if out_path.lower().endswith((".mp4", ".m4v", ".mov")):
        # A newer ffmpeg picks a clock Firefox misreads (export/mp4_clock.py).
        cmd += mp4_clock_args()
    # Subtitle flags restated, or ffmpeg switches the first of several
    # subtitle tracks on by itself - see export/sub_flags.py.  This is the
    # step that turned on a Blu-ray rip's subtitles in an HEVC re-encode.
    cmd += ["-c:a", "copy", "-c:s", "copy",
            *subtitle_flags(in_path, out_path),
            "-progress", "pipe:1", out_path]
    return _run_progress(cmd, total_seconds, progress_cb, cancel_cb)


def detect_crop_window(path, at_seconds=0.0, src_w=0, src_h=0, frames=120):
    """Detect bars over a short run of frames from ``at_seconds`` (one pass).

    Far steadier than a single frame: cropdetect accumulates the largest picture
    it sees across the window, so brighter frames reveal the true edges and a
    momentarily dark frame can't fool it into over-cropping.  Still one ffmpeg
    pass, so it's quick enough for the preview's Auto-detect.  Returns
    ``(top, bottom, left, right)``.
    """
    if not src_w or not src_h:
        src_w, src_h = source_dimensions(path)
    if not src_w or not src_h:
        return (0, 0, 0, 0)
    cmd = ["ffmpeg", "-hide_banner", "-nostats",
           "-ss", "%.2f" % max(0.0, at_seconds), "-i", path,
           "-vf", "cropdetect=24:2:0", "-frames:v", str(frames),
           "-an", "-sn", "-f", "null", "-"]
    try:
        err = run_quick(cmd, capture_output=True, text=True, errors="replace").stderr
    except Exception:
        return (0, 0, 0, 0)
    last = None
    for m in _CROP_RE.finditer(err):
        last = tuple(int(g) for g in m.groups())
    if not last:
        return (0, 0, 0, 0)
    w, h, x, y = last
    return (max(0, y), max(0, src_h - h - y),
            max(0, x), max(0, src_w - w - x))


def extract_frame(path, out_png, at_seconds=None):
    """Pull a single representative frame from ``path`` to ``out_png`` (PNG).

    Defaults to ~40% into the file, past any black intro.  Returns True on
    success.  Used by the crop preview to show a real frame to crop against.
    """
    if at_seconds is None:
        dur = source_duration(path)
        at_seconds = dur * 0.4 if dur > 0 else 0.0
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", "%.2f" % at_seconds, "-i", path,
        "-frames:v", "1", out_png,
    ]
    try:
        rc = run_quick(cmd, capture_output=True).returncode
        return rc == 0 and os.path.exists(out_png) and os.path.getsize(out_png) > 0
    except Exception:
        return False
