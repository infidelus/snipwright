"""Finding and clearing up Quick Stream Fix working copies.

When a recording needs repairing before it can be cut, Snipwright remuxes it
into the system temporary folder and edits that copy instead.  Those working
copies are whole video files - frequently several gigabytes - and until now
nothing ever removed them.

On Linux that went unnoticed because `/tmp` is cleared at reboot.  On Windows
`%TEMP%` is never cleared automatically, so a few sessions of repairing
broadcast recordings can quietly consume tens of gigabytes.  Disk Cleanup and
Storage Sense can remove them, but neither is on by default and neither is
something a user should have to know about to use a video editor.

The rule here is that a working copy is dead as soon as nothing is reading it:
it exists only so the editor has something valid to cut, and once the session
that made it has finished there is no reason to keep it.  A copy left behind by
a crash is caught later by age.
"""

import logging
import os
import tempfile

from utils.numfmt import decimal

log = logging.getLogger("snipwright")

# What the editor names its working copies: "<recording> - QSF.ts", and
# "<recording> - QSF (2).ts" when the first name is already in use.
MARKER = " - QSF"

# Only ever consider files that look like video, so a stray match on the marker
# can't delete something unrelated.
VIDEO_EXTS = {".ts", ".m2ts", ".mkv", ".mp4", ".mov", ".avi",
              ".mpg", ".mpeg", ".vob", ".m2v"}


# Working copies live in a folder of their own inside the chosen one.  They
# used to sit loose in it, named "<recording> - QSF.ts" - which is also what
# Quick Stream Fix's Save a Copy suggests for a repaired copy kept beside the
# recording on purpose.  Pointed at a recordings folder, the age sweep below
# would have deleted those kept copies (code scan, 2026-11-13).
WORKING_SUBFOLDER = "snipwright-working"


def temp_dir():
    """Where working copies are written: a folder of our own inside
    base_dir(), so the sweep can never reach anything else."""
    base = base_dir()
    sub = os.path.join(base, WORKING_SUBFOLDER)
    try:
        os.makedirs(sub, exist_ok=True)
        if os.access(sub, os.W_OK):
            return sub
    except OSError:
        pass
    log.warning("Could not use %s for working copies; using %s itself.",
                sub, base)
    return base


def _sweep_folders(folder=None):
    """The folders the listing and the sweeps look in.

    Our own subfolder - plus, while copies made by older versions may still
    be lying loose in it, the system temporary folder itself, but only when
    that IS the chosen folder: nothing a person keeps on purpose lives there.
    A folder the user chose is never swept outside our subfolder.
    """
    if folder:
        return [folder]
    folders = [temp_dir()]
    base = base_dir()
    if os.path.normcase(os.path.abspath(base)) == \
            os.path.normcase(os.path.abspath(tempfile.gettempdir())):
        folders.append(base)
    return folders


def base_dir():
    """The folder chosen for working copies (the setting), or the system
    temporary folder.

    The system temporary folder unless the Working folder setting is Use
    folder and `settings.qsf_temp_dir` names one.  Configurable because retention does not solve the
    problem it looks like it solves: cleaning up afterwards is no help when a
    single working copy needs more room than the drive has in the first
    place, and a working copy is a full remux of the source - roughly the
    size of the original recording.  On Windows the system temporary folder
    is on the system drive, which is the smallest one on most machines and
    the worst place to put several gigabytes of video.

    Falls back silently to the system folder when the configured path is
    missing, is not a folder, or cannot be written to.  A repair that refuses
    to run because a setting has gone stale - a disconnected share, a renamed
    drive - would be a worse failure than the one this exists to prevent.
    """
    chosen = _chosen_folder()
    if chosen:
        return chosen
    return tempfile.gettempdir()


def working_mode(settings=None):
    """"auto" or "folder" - the Working folder choice in Settings.

    Automatic is how Snipwright has always worked: Quick Stream Fix and the
    Joiner use the system temporary folder, and a save writes its working
    files beside the file being saved.  Use folder sends all three to the
    folder chosen.

    The choice was added after the folder (2.19.0).  A setting saved before
    then has a folder and no choice, and a folder was only ever set by
    someone who wanted it used, so that reads as Use folder.
    """
    if settings is None:
        try:
            from config.loader import ensure_config
            settings = ensure_config().get("settings", {}) or {}
        except Exception:
            settings = {}
    mode = str(settings.get("working_folder_mode", "") or "").strip()
    folder = str(settings.get("qsf_temp_dir", "") or "").strip()
    if mode not in ("auto", "folder"):
        mode = "folder" if folder else "auto"
    if mode == "folder" and not folder:
        mode = "auto"
    return mode


def _chosen_folder():
    """The folder Use folder names, when that is the choice and the folder
    can be written to; otherwise "".

    Falls back quietly (with a warning in the log) for the reason base_dir()
    gives: a repair or a save that refuses to run because a share has gone
    away would be worse than one that runs somewhere else.
    """
    try:
        from config.loader import ensure_config
        settings = ensure_config().get("settings", {}) or {}
    except Exception:
        return ""
    if working_mode(settings) != "folder":
        return ""
    configured = str(settings.get("qsf_temp_dir", "") or "").strip()
    expanded = os.path.expanduser(configured)
    if os.path.isdir(expanded) and os.access(expanded, os.W_OK):
        return expanded
    log.warning(
        "The working folder is not usable, falling back to the system "
        "temporary folder (and to the output folder while saving): %s",
        expanded,
    )
    return ""


# What a save's own working folder is called, inside WORKING_SUBFOLDER.  One
# per save, so two saves at once - the editor and the Batch Manager - can
# never meet, and a crash leaves one folder to sweep rather than loose files.
SAVE_PREFIX = "save-"


def save_work_root():
    """Where a save writes its working files, or None to write them beside
    the output as always (Automatic, or a chosen folder that has gone).

    Never the system temporary folder: on Linux that is very often held in
    memory (tmpfs), and a long HD save's working file there would sit in RAM
    beside whatever else is running.  Automatic keeps saves out of it.
    """
    if not _chosen_folder():
        return None
    return temp_dir()


def prune_save_leftovers(max_age_days):
    """Remove save and Joiner working folders left by a crash.

    Each save and each join removes its own folder when it finishes, however
    it finishes - except a save whose finished file could not be copied to
    the output folder, which is left so the file can be rescued (the error
    says where).  Age protects one still in use by another Snipwright.
    Returns (folders_deleted, bytes_reclaimed).
    """
    try:
        days = float(max_age_days)
    except (TypeError, ValueError):
        return 0, 0
    if days <= 0:
        return 0, 0
    import shutil
    import time
    cutoff = time.time() - days * 86400
    root = os.path.join(base_dir(), WORKING_SUBFOLDER)
    try:
        names = os.listdir(root)
    except OSError:
        return 0, 0
    gone = freed = 0
    for name in names:
        if not (name.startswith(SAVE_PREFIX)
                or name.startswith("snipwright-joiner-")):
            continue
        path = os.path.join(root, name)
        try:
            if not os.path.isdir(path) or os.path.islink(path):
                continue
            newest = os.path.getmtime(path)
            size = 0
            for dirpath, _dirs, files in os.walk(path):
                for f in files:
                    st = os.stat(os.path.join(dirpath, f))
                    size += st.st_size
                    newest = max(newest, st.st_mtime)
        except OSError:
            continue
        if newest >= cutoff:
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            gone += 1
            freed += size
    return gone, freed


# What happens to working copies once they have been used: the Working copies
# choice in Settings > Maintenance (2.20.15, GitHub #21).  A working copy is a
# remux of a recording that is still there, so once a save has been made from
# it there is nothing in it worth keeping by default - and on Linux /tmp is
# often held in memory, where a few of them fill it within a day.
CLEANUP_AFTER_SAVE = "after_save"   # delete once saved from; leftovers by age
CLEANUP_DAYS = "days"               # keep every copy until it reaches the age
CLEANUP_KEEP = "keep"               # never delete one automatically
CLEANUP_MODES = (CLEANUP_AFTER_SAVE, CLEANUP_DAYS, CLEANUP_KEEP)


def _settings_or_config(settings):
    if settings is not None:
        return settings
    try:
        from config.loader import ensure_config
        return ensure_config().get("settings", {}) or {}
    except Exception:
        return {}


def cleanup_mode(settings=None):
    """"after_save", "days" or "keep".

    A setting saved before the choice existed has only the age, and an age of
    0 ("never") was the one way to keep working copies, so that reads as
    Keep; anything else gets the new default.
    """
    settings = _settings_or_config(settings)
    mode = str(settings.get("qsf_cleanup", "") or "").strip()
    if mode in CLEANUP_MODES:
        return mode
    try:
        days = float(settings.get("qsf_temp_max_age_days", 7))
    except (TypeError, ValueError):
        days = 7
    return CLEANUP_KEEP if days <= 0 else CLEANUP_AFTER_SAVE


def sweep_age_days(settings=None):
    """The age at which the sweeps delete leftovers, or 0 for never (Keep)."""
    settings = _settings_or_config(settings)
    if cleanup_mode(settings) == CLEANUP_KEEP:
        return 0
    try:
        days = float(settings.get("qsf_temp_max_age_days", 7))
    except (TypeError, ValueError):
        days = 7
    # 0 meant "never" before the choice existed; with an age-based choice
    # made explicitly, fall back to the default rather than never.
    return days if days > 0 else 7


def is_our_working_copy(path):
    """Whether `path` is a working copy in the working folder itself.

    Stricter than looks_like_working_copy(): Quick Stream Fix's Save a Copy
    suggests "<recording> - QSF.ts" beside the recording, and a person may
    open that kept copy and save from it.  Only a copy in the folders the
    sweeps look in is ever deleted after a save.
    """
    if not path or not looks_like_working_copy(path):
        return False
    here = _norm(os.path.dirname(os.path.abspath(path)))
    return any(here == _norm(f) for f in _sweep_folders())


def looks_like_working_copy(path):
    """Whether `path` is one of ours.

    Deliberately strict: the marker must be in the file name *and* the
    extension must be a video one.  This function decides what gets deleted, so
    a false positive is somebody's data.
    """
    stem, ext = os.path.splitext(os.path.basename(path))
    return MARKER in stem and ext.lower() in VIDEO_EXTS


def list_working_copies(folder=None):
    """Every working copy in the temp folder, newest first.

    Returns a list of (path, size_bytes, mtime).  Unreadable entries are
    skipped rather than raising - this feeds a settings page, not a backup.
    """
    out = []
    paths = []
    for each in _sweep_folders(folder):
        try:
            paths += [os.path.join(each, n) for n in os.listdir(each)]
        except OSError:
            continue
    for path in paths:
        if not looks_like_working_copy(path):
            continue
        try:
            if not os.path.isfile(path):
                continue
            st = os.stat(path)
        except OSError:
            continue
        out.append((path, st.st_size, st.st_mtime))
    out.sort(key=lambda row: row[2], reverse=True)
    return out


def human_size(num, shown=False):
    """A size a person can read: '2.4 GB'.  `shown` writes the decimal
    the interface language's way ('2,4 GB' in German); the log keeps '.'."""
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            if unit == "bytes":
                return "%.0f %s" % (num, unit)
            return "%s %s" % (decimal(num, 1) if shown else "%.1f" % num, unit)
        num /= 1024.0
    return "%.1f TB" % num


def _norm(path):
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def delete(paths, keep=()):
    """Delete the given working copies, skipping anything in `keep`.

    `keep` is the set of files something is still reading - the recording open
    in the editor, and the source of any export running in the background.
    Returns (files_deleted, bytes_reclaimed).
    """
    protected = {_norm(p) for p in keep if p}
    freed = 0
    count = 0
    for path in paths:
        if _norm(path) in protected:
            continue
        if not looks_like_working_copy(path):
            continue          # never delete something we didn't create
        try:
            size = os.path.getsize(path)
            os.remove(path)
        except OSError:
            continue
        freed += size
        count += 1
    return count, freed


def prune_orphans(max_age_days, keep=(), folder=None):
    """Remove working copies left behind by an earlier session.

    Age is the safeguard: a second copy of Snipwright may be running with a
    working copy of its own, and deleting that would break somebody's edit
    mid-session.  A file older than the threshold cannot belong to a session
    that started today.  0 or less disables the sweep entirely.

    Returns (files_deleted, bytes_reclaimed).
    """
    try:
        days = float(max_age_days)
    except (TypeError, ValueError):
        return 0, 0
    if days <= 0:
        return 0, 0

    import time
    cutoff = time.time() - days * 86400
    stale = [p for p, _s, m in list_working_copies(folder) if m < cutoff]
    return delete(stale, keep=keep)
