"""Is there room to save this?  Checked before a save starts, not found out
an hour in.

A save needs more than the finished file.  Measured during the 2.19.0 work (2026-12-05),
the most a save ever had on the output drive at once, against the
estimate the Info panel shows:

    .ts   2.06 x      (the finished file, then a rewrite of it beside itself)
    .mkv  2.00 x      (a .ts working copy, then the .mkv made from it)
    .mp4  2.02 x

and every finished file came within 3% of the estimate.  So the rule is
2.2 x the estimate plus half a gigabyte on the drive that does the work, and
1.1 x on a drive that only receives the finished file.

With the Working folder set to Use folder, the work happens there and only
the finished file reaches the output folder.  When the two are on the same
drive the finished file is renamed rather than copied, so that drive needs
the working figure once, not both figures added together.

Nothing here refuses a save.  The caller warns and lets the person decide -
an estimate can be wrong, and a drive may be about to have room made on it.
"""

import logging
import os
import shutil

log = logging.getLogger("snipwright")

WORK_FACTOR = 2.2          # the drive the save works on
FINISHED_FACTOR = 1.1      # a drive that only receives the finished file
MARGIN = 512 * 1024 * 1024  # half a gigabyte, once per drive


def _existing(path):
    """The nearest folder that exists at or above `path` - the output folder
    of a save may not have been made yet."""
    path = os.path.abspath(os.path.expanduser(path or "."))
    while path and not os.path.isdir(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path or os.sep


def free_bytes(path):
    """Free space where `path` would be written, or None if it can't be read
    (a share that has gone away, say)."""
    try:
        return shutil.disk_usage(_existing(path)).free
    except OSError:
        return None


def _drive(path):
    try:
        return os.stat(_existing(path)).st_dev
    except OSError:
        return None


def gb(num):
    """'4.3 GB' - for the log and the batch message."""
    return "%.1f GB" % (num / (1024.0 ** 3))


def _need(est, factor):
    return int(est * factor) + MARGIN


def requirements(est_bytes, out_path, work_root=None, work_before=0):
    """What each drive needs for one save: a list of (folder, bytes needed).

    `est_bytes` is the estimate of the finished file.  `work_root` is where
    the work happens (None: beside the output, Automatic).  `work_before` is
    space taken in the working folder before the save itself begins - the
    Joiner's scene pieces and joined file - and is added there.
    """
    out_dir = os.path.dirname(os.path.abspath(out_path)) or "."
    if not work_root:
        return [(out_dir, _need(est_bytes, WORK_FACTOR) + int(work_before))]
    work = _need(est_bytes, WORK_FACTOR) + int(work_before)
    if _drive(work_root) is not None and _drive(work_root) == _drive(out_dir):
        return [(work_root, work)]
    return [(work_root, work), (out_dir, _need(est_bytes, FINISHED_FACTOR))]


def merge(reqs):
    """Add up requirements that land on the same drive, keeping the first
    folder named for each."""
    merged = []
    seen = {}
    for folder, need in reqs:
        key = _drive(folder)
        if key is not None and key in seen:
            i = seen[key]
            merged[i] = (merged[i][0], merged[i][1] + need)
            continue
        if key is not None:
            seen[key] = len(merged)
        merged.append((folder, need))
    return merged


def shortfalls(reqs, label="Save"):
    """Check each drive, log the figures, and return the short ones as
    (folder, needed, free).  A drive whose free space can't be read is
    logged and passed - a warning built on a guess would be worse than none.
    """
    short = []
    for folder, need in merge(reqs):
        free = free_bytes(folder)
        if free is None:
            log.info("%s: free space in %s could not be read; not checked.",
                     label, folder)
            continue
        log.info("%s: %s has %s free, needs about %s.",
                 label, folder, gb(free), gb(need))
        if free < need:
            short.append((folder, need, free))
    return short


def describe(short):
    """The shortfalls in plain English, on ONE line - the Batch Manager's
    Status column shows only a message's first line, and the figures were
    on the second (seen in testing, 2026-12-07).  The editor's warning is
    translated separately."""
    return " ".join(
        "%s has %s free; about %s is needed." % (folder, gb(free), gb(need))
        for folder, need, free in short)


def save_check(est_bytes, out_path, label="Save"):
    """Shortfalls for an ordinary save (Save Video, a batch job)."""
    from utils.qsf_temp import save_work_root
    if not est_bytes or est_bytes <= 0:
        log.info("%s: no size estimate, so free space was not checked.",
                 label)
        return []
    log.info("%s: estimated size %s.", label, gb(est_bytes))
    return shortfalls(requirements(est_bytes, out_path, save_work_root()),
                      label)


def join_check(est_bytes, out_path, processed, label="Join"):
    """Shortfalls for a Joiner render.

    The Joiner always works in the working folder (temp_dir): every scene
    piece and the joined file are there at once, about 2.2 x between them.
    Then either the joined file is written out in its final format (1.1 x
    on the output), or - when the profile processes the picture or sound -
    it goes through an ordinary save, which needs what a save needs, with
    the pieces still on disk.
    """
    from utils.qsf_temp import temp_dir, save_work_root
    if not est_bytes or est_bytes <= 0:
        log.info("%s: no size estimate, so free space was not checked.",
                 label)
        return []
    log.info("%s: estimated size %s.", label, gb(est_bytes))
    pieces = _need(est_bytes, WORK_FACTOR) - MARGIN
    joiner_dir = temp_dir()
    if processed:
        reqs = requirements(est_bytes, out_path, save_work_root())
        reqs.append((joiner_dir, pieces))
    else:
        reqs = [(joiner_dir, pieces + MARGIN),
                (os.path.dirname(os.path.abspath(out_path)) or ".",
                 _need(est_bytes, FINISHED_FACTOR))]
    return shortfalls(reqs, label)


def entry_estimate(source, start, end, total_duration=None):
    """Bytes a Joiner scene is likely to take: the recording's size in
    proportion to the scene's share of its running time.  Cruder than the
    frame index's estimate, and enough for a free-space check."""
    try:
        size = os.path.getsize(source)
    except OSError:
        return 0
    span = max(0.0, float(end or 0) - float(start or 0))
    dur = float(total_duration or 0)
    if dur <= 0:
        try:
            import av
            with av.open(source) as c:
                dur = float(c.duration or 0) / 1_000_000
        except Exception:
            dur = 0.0
    if dur <= 0 or span <= 0:
        return 0
    return int(size * min(1.0, span / dur))


def copy_check(size_bytes, dest_path, label="Copy"):
    """Shortfalls for writing one file of about `size_bytes` straight to
    `dest_path` - a Quick Stream Fix copy (a full remux, about the size of
    the recording) or a Trim and Copy (exactly the bytes chosen).  Nothing
    is made beside it, so 1.1 x plus the margin."""
    if not size_bytes or size_bytes <= 0:
        log.info("%s: no size known, so free space was not checked.", label)
        return []
    log.info("%s: about %s to write.", label, gb(size_bytes))
    folder = dest_path if os.path.isdir(dest_path) else \
        (os.path.dirname(os.path.abspath(dest_path)) or ".")
    return shortfalls([(folder, _need(size_bytes, FINISHED_FACTOR))], label)
