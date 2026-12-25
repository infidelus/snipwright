"""Helpers for building Qt file-dialog filter strings.

On Linux, Qt's native file picker is case-sensitive: a filter of ``*.mp4``
will not match ``VIDEO.MP4``.  ``video_filter`` expands each extension to
both its lower- and upper-case forms so capital-extension files are visible
by default, without having to switch to "All files" first.

The names in a filter ("Videos", "All files") are shown in the dialog, so
they are translated - when the filter is built, which is why the filters
here are functions called as a dialog opens, not constants worked out at
import, before the interface language is set.  Label names are marked with
QT_TRANSLATE_NOOP in the "FileFilters" context so lupdate collects them.

Usage::

    from PySide6.QtCore import QT_TRANSLATE_NOOP
    from utils.filters import video_filter

    video_filter(QT_TRANSLATE_NOOP("FileFilters", "Videos"),
                 ".ts", ".m2ts", ".mkv", ".mp4", ".mov", ".avi")
    # -> "Videos (*.ts *.TS *.m2ts *.M2TS *.mkv *.MKV ...);;All files (*)"
"""

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication

# Written out as a literal at each use as well: lupdate reads the context
# only from a literal.
CONTEXT = "FileFilters"


def video_filter(label, *exts):
    """Return a Qt file-dialog filter string that matches extensions in both
    lower and upper case, with "All files (*)" as a fallback.

    *label* is the English name, marked with QT_TRANSLATE_NOOP in the
    "FileFilters" context; it is translated here.  *exts* should be
    lowercase, with the leading dot (e.g. ``".mp4"``).  Extensions whose
    lower- and upper-case forms are identical are listed once.
    """
    globs = []
    for ext in exts:
        lower = "*" + ext.lower()
        upper = "*" + ext.upper()
        globs.append(lower)
        if upper != lower:
            globs.append(upper)
    return "%s (%s);;%s" % (
        QCoreApplication.translate(CONTEXT, label), " ".join(globs),
        QCoreApplication.translate("FileFilters", "All files (*)"))


def video_open_filter():
    """Name filter for "open a video" dialogs.  The cutter decodes through
    ffmpeg, so the mainstream containers all open; ".ts" and ".mkv" remain
    the primary formats, with the others offered for convenience and "All
    files" as a fall-back so nothing is ever blocked from opening.  ".avi" is
    old but still turns up in older recordings, so it's included too.  Here
    rather than in main.py because the main window's project commands use it
    as well."""
    return video_filter(QT_TRANSLATE_NOOP("FileFilters", "Videos"),
                        ".ts", ".m2ts", ".mkv", ".mp4", ".mov", ".avi",
                        ".mpg", ".mpeg", ".vob", ".m2v", ".bin")


def video_save_filter():
    """Name filter for "save a video" dialogs.  Listing the common
    broadcast/video extensions (and defaulting to it) means a Save As into a
    folder of recordings shows the videos already there, rather than every
    file or nothing useful."""
    return video_filter(QT_TRANSLATE_NOOP("FileFilters", "Videos"),
                        ".ts", ".m2ts", ".mkv", ".mp4", ".mpg", ".mpeg")
