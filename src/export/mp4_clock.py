"""Keep an .mp4's overall clock at 1,000 ticks a second.

An .mp4 has a clock of its own, beside each track's, and the short delay
before a track starts is written in it.  ffmpeg always used 1,000 ticks a
second; newer versions choose one that fits every track exactly, which for a
file with H.264, 44.1 kHz sound and captions is 441,000,000.  Firefox and
browsers built on it misread the start delay written that way and play the
file without its sound - for minutes on a long video, all the way through a
short one - while every other player tried is fine (issue 18, 2026-12-20).
A copy of the reporter's file with only that clock changed plays properly.

Every ffmpeg command that writes an .mp4 must therefore state the clock.
Add mp4_clock_args() to its output options.
"""

import logging

from utils.proc import run_quick

logger = logging.getLogger(__name__)

# What ffmpeg answered, once it has: True or False.  A check that failed is
# not kept, so one slow moment cannot leave it off until the next restart.
_known = None


def _clock_option_known():
    """Whether the installed ffmpeg has the option at all.

    One too old to know it would refuse the whole command, and uses 1,000
    anyway.
    """
    global _known
    if _known is None:
        try:
            out = run_quick(["ffmpeg", "-hide_banner", "-h", "muxer=mp4"],
                            capture_output=True, text=True, errors="replace").stdout
        except OSError:
            out = ""
        if not out:
            logger.warning("ffmpeg did not list its .mp4 options; the .mp4's "
                           "clock is left to it.")
            return False
        _known = "-movie_timescale" in out
    return _known


def mp4_clock_args():
    """ffmpeg output options that set an .mp4's clock to 1,000."""
    return ["-movie_timescale", "1000"] if _clock_option_known() else []
