#!/usr/bin/env python3
"""Entry point for the standalone Snipwright Watcher (tray app).

Run it directly:

    .venv/bin/python src/watcher.py

or let it start on login via Settings → "Start the watcher automatically".

It runs as its own process, separate from the editor, so it can quietly scan
recordings in the background whether or not the editor is open.
"""

import os
import sys

# Windows pops (and focuses) a console window for every helper process we run -
# ffmpeg, ffprobe, mkvmerge, Comskip - which makes it impossible to work in
# another application while an export is going.  Patch that away before
# anything can be launched.  No effect on Linux or macOS.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from utils.nowindow import install as _install_nowindow
_install_nowindow()
# A starting folder that has gone makes every mkvmerge run abort - see
# utils/startdir.py.  Before anything starts a helper.
from utils.startdir import ensure_reachable as _ensure_start_dir
_ensure_start_dir()
# Before anything imports numpy - see utils/blas_threads.py.
from utils.blas_threads import use_one_thread as _use_one_blas_thread
_use_one_blas_thread()
import logging

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QLockFile

from watch.tray import WatcherTray
from watch.single_instance import watcher_lock_path


def main():
    # Write to a proper per-day log file (its own 'watcher' family) so a
    # background run launched from the Extras menu or autostart - with no
    # terminal attached - still leaves a trace of what it decided to do.  It
    # goes in the watcher's own config folder, alongside watch.json and the
    # processed/ignore lists, so the tray's "Open config folder" reaches it.
    # The watcher is a separate helper app, so its retention comes from its own
    # config (watch.json), not the editor's settings.
    try:
        from utils.applog import configure_logging
        from config.loader import CONFIG_DIR
        from watch.config import WatchConfig
        log_file = configure_logging(
            str(CONFIG_DIR),
            0,                       # prune by count only, not by age
            False,                   # the watcher's decision log isn't verbose
            app_tag="watcher",
            max_files=WatchConfig.load().log_max_files,
        )
        logging.getLogger("snipwright.watch").info(
            "Starting Snipwright Watcher"
        )
        from utils.startdir import moved_from as _start_dir_moved
        if _start_dir_moved:
            logging.getLogger("snipwright.watch").info(
                "Started from a folder that can no longer be reached "
                "(%s: %s); working from %s instead.",
                _start_dir_moved[0], _start_dir_moved[1], os.getcwd())
        if log_file is not None:
            logging.getLogger("snipwright.watch").info(
                "Logging to %s", log_file
            )
    except Exception:
        # Never let a logging problem stop the watcher starting.
        logging.basicConfig(level=logging.INFO)

    # Group any Watcher windows under its own launcher (snipwright-watcher.desktop)
    # rather than appearing as a stray panel icon.  Set before the QApplication
    # exists, as in main.py, or the desktop portal registration logs "Failed to
    # register with host portal" on every start.
    QApplication.setApplicationName("snipwright-watcher")
    QApplication.setDesktopFileName("snipwright-watcher")
    app = QApplication(sys.argv)
    app.setApplicationDisplayName("Snipwright Watcher")
    # A tray app must not quit when its (optional) windows close.
    app.setQuitOnLastWindowClosed(False)

    # Match the editor: apply the chosen Light/Dark theme and UI language (both
    # read from the editor's config, where those settings live) before the tray
    # is built.  System theme / English are the defaults.
    try:
        from ui.theme import apply_theme, remember_original
        from ui.i18n import install_language
        from config.loader import migrate_legacy_config, read_config
        migrate_legacy_config()
        # Only read: the file is the editor's to write.
        cfg = read_config()

        # The watcher can be the first of the two applications to start, so it
        # may be the one that performs the migration.  It has no window to put
        # a message in, so the log is where it says so.
        from config.loader import MIGRATION_NOTE
        if MIGRATION_NOTE:
            logging.getLogger("snipwright.watch").info(MIGRATION_NOTE)
        settings = cfg.get("settings", {})
        remember_original(app)
        apply_theme(app, settings.get("theme", "system"))
        install_language(app, settings.get("language", "en"))
    except Exception:
        pass

    # Single-instance guard: refuse to start a second Watcher - two tray icons
    # and two background scanners would only fight each other.  This covers a
    # duplicate from the editor's Extras menu, autostart, or a terminal alike.
    # The lock is held for the lifetime of this process (kept alive on the
    # stack through app.exec()).
    lock = QLockFile(watcher_lock_path())
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        logging.info("Snipwright Watcher is already running; exiting.")
        return

    tray = WatcherTray(app)        # noqa: F841 - keeps the tray alive
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
