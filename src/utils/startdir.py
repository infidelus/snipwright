"""Leave a starting folder that can no longer be reached.

A program inherits its working folder from whatever started it.  If that
folder has gone - most often inside an AppImage that has since closed, whose
private mount is detached when it exits - every helper Snipwright runs
inherits it too.  ffmpeg does not care, but mkvmerge asks for its working
folder on every run and aborts when it cannot have it:

    boost::filesystem::current_path: Transport endpoint is not connected

So every .mkv save failed at the mkvmerge step, while the Batch Manager in a
copy started from the menu saved the same project without complaint
(2026-12-15: Snipwright opened from inside another AppImage's session eleven
minutes after that AppImage closed).

Nothing in Snipwright works relative to the working folder - every path it
uses is absolute - so moving to the home folder changes nothing else.  Only
a folder that cannot be reached is left; one that works is kept, so a
command-line user's relative paths still mean what they meant.
"""

import os

# Set when the start-up folder was left: (old folder, reason), for the log.
moved_from = None


def ensure_reachable():
    """Move to the home folder if the current one cannot be reached."""
    global moved_from
    try:
        os.stat(".")
        os.getcwd()
        return
    except OSError as exc:
        reason = exc.strerror or str(exc)
    try:
        # getcwd() itself fails here, but the kernel still knows the path.
        old = os.readlink("/proc/self/cwd")
    except OSError:
        old = "?"
    home = os.path.expanduser("~")
    for folder in (home, os.path.sep):
        try:
            os.chdir(folder)
        except OSError:
            continue
        moved_from = (old, reason)
        return
