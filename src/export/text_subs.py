"""Carry an MP4's text subtitles (mov_text) through a cut.

PlayOn Home - and iTunes, and phones - record captions into an MP4 as a
mov_text track: plain text with timings.  The cut cannot carry one.  The
.mp4 and .mkv saves are cut through a transport stream, and a transport
stream has no place for text subtitles, so the track used to vanish from
every save of such a recording (reported on Reddit, 2026-11).  Matroska
cannot take mov_text as it is either, so routing an .mkv save through a
Matroska intermediate lost it too.

Text needs none of the cutting machinery anyway.  The captions are read
from the source, each one is moved onto the output's timeline - kept where
it falls in a kept scene, trimmed where it straddles a cut, dropped where it
lies wholly in cut material - and the result is added to the finished file:
as mov_text again in an .mp4, and as SubRip in an .mkv, which is the text
subtitle Matroska holds.  Text to text, so nothing is lost either way.

Times come from the frame index, as the chapter marks' do (see
_marks_in_output in chapters.py), so a caption lands on the same picture it
was on in the source.
"""

import json
import logging
import os
import re
import subprocess

logger = logging.getLogger(__name__)

# The codecs this module carries.  mov_text is the only one met so far;
# others would need their own reasoning about how they reach the cut.
CARRIED_CODECS = ("mov_text",)

# A caption piece shorter than this, after trimming at a cut, is a sliver of
# a caption that belongs to the removed material - not worth showing.
_MIN_PIECE = 0.010

# The flags worth keeping on a subtitle track (as export/sub_flags.py).
_FLAGS = ("default", "forced", "hearing_impaired", "visual_impaired",
          "comment", "descriptions")


def text_tracks(path):
    """The source's mov_text tracks, as dicts in stream order.

    Each has the absolute stream `index`, its `language` and `title` (either
    may be ""), and `flags`, the disposition flags that are set.  [] when
    there are none or the file cannot be probed.
    """
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries",
             "stream=index,codec_name:stream_tags=language,title,handler_name"
             ":stream_disposition=" + ",".join(_FLAGS),
             "-of", "json", path],
            capture_output=True, text=True, errors="replace", timeout=60,
        ).stdout
        streams = json.loads(out or "{}").get("streams", [])
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.debug("Could not probe %s for text subtitles", path,
                     exc_info=True)
        return []
    tracks = []
    for s in streams:
        if s.get("codec_name") not in CARRIED_CODECS:
            continue
        tags = s.get("tags") or {}
        disp = s.get("disposition") or {}
        language = tags.get("language") or ""
        if language == "und":
            language = ""
        # An MP4 names a track by its handler; ffmpeg's default handler
        # names ("SubtitleHandler" and the like) say nothing, so are not
        # carried as a title.
        title = tags.get("title") or tags.get("handler_name") or ""
        if title.lower().endswith("handler"):
            title = ""
        tracks.append({
            "index": s.get("index"),
            "language": language,
            "title": title,
            "flags": [f for f in _FLAGS if disp.get(f)],
        })
    return tracks


_SRT_TIME = re.compile(
    r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")


def _srt_seconds(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000.0


def parse_srt(text):
    """[(start, end, text)] from SubRip text, in file order."""
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("﻿", "")):
        lines = block.strip("\r\n").splitlines()
        for i, line in enumerate(lines):
            m = _SRT_TIME.search(line)
            if m:
                start = _srt_seconds(*m.group(1, 2, 3, 4))
                end = _srt_seconds(*m.group(5, 6, 7, 8))
                body = "\n".join(l.rstrip("\r") for l in lines[i + 1:])
                if body.strip():
                    cues.append((start, end, body))
                break
    return cues


def read_cues(source_path, stream_index, work_path, run=None):
    """The captions of one track, timed on the source's own clock.

    FFmpeg decodes the track to SubRip (into `work_path`, removed after),
    which deals with mov_text's text encoding and styling.  -copyts keeps
    the source's timestamps rather than re-basing them on the file's start,
    so they can be compared directly with the frame index's, whatever the
    file's start time.
    """
    if run is None:
        def run(cmd):
            return subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-copyts",
           "-i", source_path, "-map", "0:%d" % stream_index,
           "-c:s", "srt", "-f", "srt", work_path]
    try:
        proc = run(cmd)
        if proc.returncode != 0 or not os.path.exists(work_path):
            raise RuntimeError(
                "ffmpeg could not read subtitle stream %d (rc=%s): %s"
                % (stream_index, proc.returncode,
                   (proc.stderr or "").strip()[:300]))
        with open(work_path, encoding="utf-8", errors="replace") as f:
            return parse_srt(f.read())
    finally:
        if os.path.exists(work_path):
            try:
                os.remove(work_path)
            except OSError:
                pass


def map_cues(cues, spans):
    """Move source-timed captions onto the output's timeline.

    `spans` is one (start, end, out_offset) per kept scene, in seconds: the
    scene's start and end on the source's clock (the same clock as the
    cues), and where that scene starts in the output.  A caption is kept for
    whatever part of it falls inside a kept scene - so one straddling a cut
    is trimmed to the cut, and one spanning a whole removed section shows on
    both sides of it.
    """
    out = []
    for start, end, text in cues:
        if end <= start:
            continue
        for s_start, s_end, offset in spans:
            a = max(start, s_start)
            b = min(end, s_end)
            if b - a < _MIN_PIECE:
                continue
            out.append((offset + (a - s_start), offset + (b - s_start), text))
    out.sort(key=lambda c: (c[0], c[1]))
    return out


def _srt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for n, (start, end, text) in enumerate(cues, 1):
            f.write("%d\n%s --> %s\n%s\n\n"
                    % (n, _srt_time(start), _srt_time(end), text))


def _subtitle_count(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=index", "-of", "json", path],
            capture_output=True, text=True, errors="replace", timeout=60,
        ).stdout
        return len(json.loads(out or "{}").get("streams", []))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _iso639_2(language):
    """mkvmerge and the MP4 muxer want a three-letter code; an MP4's own
    track already has one, so this only filters out anything unusable."""
    return language if re.fullmatch(r"[a-z]{3}", language or "") else ""


def add_to_output(out_path, out_kind, tracks, srt_paths, mkvmerge=None,
                  run=None):
    """Add the re-timed caption files to the finished file, in place.

    `out_kind` is "mp4" (written back as mov_text) or "mkv" (as SubRip).
    `run(cmd)` runs a command and returns an object with returncode, stdout
    and stderr - the exporter's cancellable runner.  Returns None on success,
    or the reason it failed, in English, with the file left as it was.
    """
    if run is None:
        def run(cmd):
            return subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    before = _subtitle_count(out_path)
    if before is None:
        return "the finished file could not be read"
    tmp = out_path + ".subs.tmp" + (".mkv" if out_kind == "mkv" else ".mp4")

    if out_kind == "mkv" and mkvmerge:
        cmd = [mkvmerge, "-o", tmp, out_path]
        for track, srt in zip(tracks, srt_paths):
            lang = _iso639_2(track["language"])
            if lang:
                cmd += ["--language", "0:" + lang]
            if track["title"]:
                cmd += ["--track-name", "0:" + track["title"]]
            # Stated, never left to mkvmerge, which marks a track default by
            # itself.  The source's flags decide (see export/sub_flags.py).
            cmd += ["--default-track-flag",
                    "0:" + ("yes" if "default" in track["flags"] else "no"),
                    "--forced-display-flag",
                    "0:" + ("yes" if "forced" in track["flags"] else "no"),
                    "--sub-charset", "0:UTF-8", srt]
        proc = run(cmd)
        # mkvmerge exits 1 for warnings, with the file written.
        ok = proc.returncode in (0, 1)
    else:
        # -copyts: every input keeps its own timestamps.  Without it FFmpeg
        # moves each input to start at zero - a caption file whose first
        # caption is ten seconds in would have had every caption brought
        # ten seconds early.  The captions are already on the output's
        # clock (see _carry_text_subtitles in subtitles.py).
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
               "-copyts", "-i", out_path]
        for srt in srt_paths:
            cmd += ["-sub_charenc", "UTF-8", "-i", srt]
        # Not the data streams: an .mp4's chapters are a text track that
        # ffprobe lists as data, and -map_chapters below writes them again -
        # mapping it as well left the file with two.
        cmd += ["-map", "0", "-map", "-0:d"]
        for n in range(len(srt_paths)):
            cmd += ["-map", "%d:0" % (n + 1)]
        cmd += ["-c", "copy", "-map_metadata", "0", "-map_chapters", "0"]
        sub_codec = "srt" if out_kind == "mkv" else "mov_text"
        # Every subtitle track's flags stated, the existing ones as they
        # are: any -disposition turns off ffmpeg's guessing of a default
        # track (export/sub_flags.py).
        from export.sub_flags import subtitle_flags
        cmd += subtitle_flags(out_path) if out_kind == "mkv" else []
        for n, track in enumerate(tracks):
            k = before + n
            cmd += ["-c:s:%d" % k, sub_codec,
                    "-disposition:s:%d" % k,
                    "+".join(track["flags"]) if track["flags"] else "0"]
            lang = _iso639_2(track["language"])
            if lang:
                cmd += ["-metadata:s:s:%d" % k, "language=" + lang]
            if track["title"]:
                cmd += ["-metadata:s:s:%d" % k, "title=" + track["title"]]
                if out_kind == "mp4":
                    cmd += ["-metadata:s:s:%d" % k,
                            "handler_name=" + track["title"]]
        if out_kind == "mp4":
            # This rewrites the whole file, so the clock is stated again.
            from export.mp4_clock import mp4_clock_args
            cmd += [*mp4_clock_args(),
                    "-movflags", "+faststart", "-f", "mp4"]
        else:
            cmd += ["-f", "matroska"]
        cmd.append(tmp)
        proc = run(cmd)
        ok = proc.returncode == 0

    try:
        if not ok or not os.path.exists(tmp):
            return "%s failed (rc=%s): %s" % (
                os.path.basename(cmd[0]), proc.returncode,
                ((proc.stdout or "") + (proc.stderr or "")).strip()[:300])
        after = _subtitle_count(tmp)
        if after != before + len(tracks):
            return ("the remuxed file has %s subtitle track(s), not %d"
                    % (after, before + len(tracks)))
        os.replace(tmp, out_path)
        return None
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
