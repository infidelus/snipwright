#!/usr/bin/env python3
"""Retitle .mkv files from their names - a one-off tidy for files renamed
before the TV and Film Renamers set the title themselves.

Snipwright saves the programme's title from the recording's broadcast guide,
which names the series, not the episode - so an episode saved and renamed
before Snipwright's renamers learned to set the title still shows "The Dukes
of Hazzard" in a player, however it is named on disk.  This tool does for a
folder of files what the renamers now do as they rename: each .mkv in the
folder and all its subfolders takes its file name, without ".mkv", as its
title:

    The Dukes of Hazzard - S04E16 - Shine on Hazzard Moon.mkv
        -> title "The Dukes of Hazzard - S04E16 - Shine on Hazzard Moon"

and, as the renamers do:

  * a second, separate title tag is removed - players read both, and mpv
    shows the two joined ("The Dukes of Hazzard / The Dukes of Hazzard");
  * a broadcaster's episode number at the very end of the description
    ("... felony theft. S4 Ep14") is taken off, because it does not always
    match TMDB's.

Nothing is re-encoded or remuxed: mkvpropedit changes the header in place,
so it is quick even over a network.  Streams, chapters, track details and
attachments are not touched.  A file that already has its title and nothing
to tidy is not opened for writing.  Snipwright's working files (anything
with ".tmp." in the name) are skipped, because a save may still be writing
them.  .mp4 files are left alone - changing their title means writing the
whole file again.

Only use it on a folder whose files are NAMED the way you want them titled -
a library the renamers have filed, not a folder of raw recordings.  Nothing
is changed until you have seen the list and pressed Apply.

It needs MKVToolNix (mkvmerge, mkvpropedit and mkvextract), which Snipwright
already uses.  It looks where Snipwright was told to find it, then on the
system path, then in the usual Windows install folder, and can be pointed
at another folder.

Run it with the launcher beside it (retitle-mkv.bat on Windows,
retitle-mkv.sh on Linux), which uses Snipwright's own Python, or from a
terminal with that Python:

    python retitle-mkv.py                  # the window
    python retitle-mkv.py --dry-run DIR    # report only, no window
    python retitle-mkv.py --apply DIR      # make the changes
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# The same code the renamers use, from the Snipwright beside this folder.
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from utils import mkv_title  # noqa: E402

WINDOWS = sys.platform.startswith("win")

# Where the MKVToolNix installer puts it on Windows, if nothing else finds it.
WINDOWS_MKVTOOLNIX = (
    os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                 "MKVToolNix"),
    os.path.join(os.environ.get("ProgramFiles(x86)",
                                r"C:\Program Files (x86)"), "MKVToolNix"),
)


def find_mkvtoolnix():
    """(found, where) - where Snipwright's settings point, then PATH, then
    the usual Windows install folders."""
    if all(mkv_title._tool(n) for n in ("mkvmerge", "mkvpropedit",
                                        "mkvextract")):
        return True, os.path.dirname(mkv_title._tool("mkvpropedit"))
    if WINDOWS:
        for folder in WINDOWS_MKVTOOLNIX:
            if mkv_title.use_mkvtoolnix_in(folder):
                return True, folder
    return False, ""


def mkv_files(folder):
    """Every .mkv beneath ``folder``, in a steady order."""
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for name in sorted(files):
            if name.lower().endswith(".mkv"):
                yield os.path.join(root, name)


def title_for(path):
    return os.path.splitext(os.path.basename(path))[0]


def scan_file(path):
    """One file's verdict: ("change" | "fine" | "skip" | "unreadable",
    [what would change, or why not])."""
    if ".tmp." in os.path.basename(path).lower():
        return "skip", ["a working file - a save may be writing it"]
    changes = []
    why = mkv_title.set_title(path, title_for(path), dry_run=True,
                              changes=changes)
    if why:
        return "unreadable", [why]
    return ("change", changes) if changes else ("fine", [])


def apply_file(path):
    """(ok, message) after retitling one file."""
    why = mkv_title.set_title(path, title_for(path))
    return why is None, why or ""


# --------------------------------------------------------------------------
# Without a window
# --------------------------------------------------------------------------

def run_cli(mode, folders):
    found, _where = find_mkvtoolnix()
    if not found:
        print("MKVToolNix (mkvmerge, mkvpropedit and mkvextract) could not "
              "be found.")
        return 2
    counts = {"change": 0, "fine": 0, "skip": 0, "unreadable": 0,
              "failed": 0}
    for folder in folders:
        for path in mkv_files(folder):
            verdict, notes = scan_file(path)
            counts[verdict] += 1
            if verdict == "unreadable":
                print("could not read:  %s  (%s)" % (path, notes[0]))
            elif verdict == "skip":
                print("skipped:         %s  (%s)" % (path, notes[0]))
            elif verdict == "change":
                if mode == "dry-run":
                    print("would change:    %s" % path)
                else:
                    ok, message = apply_file(path)
                    if not ok:
                        counts["failed"] += 1
                        print("FAILED:          %s  %s" % (path, message))
                        continue
                    print("changed:         %s" % path)
                for note in notes:
                    print("                   " + note)
    verb = "would change" if mode == "dry-run" else "changed"
    print("--- %d %s, %d already right, %d skipped, %d unreadable%s" % (
        counts["change"] - counts["failed"], verb, counts["fine"],
        counts["skip"], counts["unreadable"],
        ", %d failed" % counts["failed"] if counts["failed"] else ""))
    return 1 if counts["failed"] else 0


# --------------------------------------------------------------------------
# The window
# --------------------------------------------------------------------------

def run_gui():
    from PySide6.QtCore import QObject, QThread, Signal, Qt
    from PySide6.QtWidgets import (
        QApplication, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
        QMessageBox, QProgressBar, QPushButton, QSizePolicy, QTreeWidget,
        QTreeWidgetItem, QVBoxLayout, QWidget,
    )

    class Worker(QObject):
        """Scans, or applies, off the interface thread."""
        progress = Signal(int, int, str)
        result = Signal(str, str, list)      # verdict, path, notes
        finished = Signal()

        def __init__(self, mode, folder, plan=None):
            super().__init__()
            self.mode, self.folder = mode, folder
            self.plan = plan or []
            self.stop = False

        def run(self):
            if self.mode == "scan":
                paths = list(mkv_files(self.folder))
                for i, path in enumerate(paths, start=1):
                    if self.stop:
                        break
                    self.progress.emit(i, len(paths), path)
                    verdict, notes = scan_file(path)
                    self.result.emit(verdict, path, notes)
            else:
                for i, path in enumerate(self.plan, start=1):
                    if self.stop:
                        break
                    self.progress.emit(i, len(self.plan), path)
                    ok, message = apply_file(path)
                    self.result.emit("done" if ok else "failed", path,
                                     [message])
            self.finished.emit()

    class Window(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("Retitle .mkv files - for Snipwright "
                                "exports")
            self.resize(900, 620)
            self.plan = []
            self.thread = None
            self.worker = None

            intro = QLabel(
                "Snipwright saves a recording's title from its broadcast "
                "guide, which names the series rather than the episode. "
                "Its TV and Film Renamers now set the title to the file's "
                "new name; this does the same for files renamed before "
                "they did. Every .mkv in a folder and its subfolders takes "
                "its file name as its title, a duplicate title tag is "
                "removed, and a broadcaster's episode number is taken off "
                "the end of the description. Use it on a folder the "
                "renamers have filed. Nothing is changed until you have "
                "seen the list and pressed Apply.")
            intro.setWordWrap(True)

            self.folder = QLineEdit()
            self.folder.setPlaceholderText(
                "The folder your renamed files are in")
            browse = QPushButton("Browse…")
            browse.clicked.connect(self.choose_folder)

            found, where = find_mkvtoolnix()
            self.have_tools = found
            self.tools = QLabel()
            tools_browse = QPushButton("Find MKVToolNix…")
            tools_browse.clicked.connect(self.choose_tools)
            self.show_tools(where)

            self.scan_button = QPushButton("Scan")
            self.scan_button.clicked.connect(self.scan)
            self.apply_button = QPushButton("Apply")
            self.apply_button.setEnabled(False)
            self.apply_button.clicked.connect(self.apply)
            self.stop_button = QPushButton("Stop")
            self.stop_button.setEnabled(False)
            self.stop_button.clicked.connect(self.request_stop)

            self.tree = QTreeWidget()
            self.tree.setHeaderLabels(["File", "What changes"])
            self.tree.setColumnWidth(0, 520)
            self.groups = {}

            self.bar = QProgressBar()
            self.status = QLabel("Choose a folder, then Scan.")
            # A label asks to be as wide as its text, and this one shows
            # each file's path as it goes - let it be narrower than the
            # text so a deep folder does not widen the window mid-scan.
            self.status.setSizePolicy(QSizePolicy.Ignored,
                                      QSizePolicy.Preferred)

            row = QHBoxLayout()
            row.addWidget(QLabel("Folder:"))
            row.addWidget(self.folder, 1)
            row.addWidget(browse)
            tools_row = QHBoxLayout()
            tools_row.addWidget(self.tools, 1)
            tools_row.addWidget(tools_browse)
            buttons = QHBoxLayout()
            buttons.addWidget(self.scan_button)
            buttons.addWidget(self.apply_button)
            buttons.addWidget(self.stop_button)
            buttons.addStretch(1)

            layout = QVBoxLayout(self)
            layout.addWidget(intro)
            layout.addLayout(row)
            layout.addLayout(tools_row)
            layout.addLayout(buttons)
            layout.addWidget(self.tree, 1)
            layout.addWidget(self.bar)
            layout.addWidget(self.status)

        # -- MKVToolNix and the folder ------------------------------------

        def show_tools(self, where):
            if self.have_tools:
                self.tools.setText("MKVToolNix: found in %s" % where)
            else:
                self.tools.setText("MKVToolNix: NOT FOUND - use Find "
                                   "MKVToolNix to point at its folder.")

        def choose_tools(self):
            folder = QFileDialog.getExistingDirectory(
                self, "The folder MKVToolNix is installed in")
            if not folder:
                return
            if not mkv_title.use_mkvtoolnix_in(folder):
                QMessageBox.warning(
                    self, "Not MKVToolNix",
                    "That folder does not contain mkvmerge, mkvpropedit "
                    "and mkvextract.")
                return
            self.have_tools = True
            self.show_tools(folder)

        def choose_folder(self):
            folder = QFileDialog.getExistingDirectory(
                self, "The folder your renamed files are in",
                self.folder.text())
            if folder:
                self.folder.setText(folder)

        # -- Running a job ------------------------------------------------

        def busy(self, running):
            self.scan_button.setEnabled(not running)
            self.stop_button.setEnabled(running)
            self.apply_button.setEnabled(not running and bool(self.plan))

        def start(self, worker):
            self.worker = worker
            self.thread = QThread()
            worker.moveToThread(self.thread)
            self.thread.started.connect(worker.run)
            worker.progress.connect(self.on_progress)
            worker.result.connect(self.on_result)
            worker.finished.connect(self.thread.quit)
            worker.finished.connect(self.on_finished)
            self.busy(True)
            self.thread.start()

        def request_stop(self):
            if self.worker:
                self.worker.stop = True
                self.status.setText("Stopping after the current file…")

        def on_progress(self, i, total, path):
            self.bar.setMaximum(max(total, 1))
            self.bar.setValue(i)
            text = "%d of %d: %s" % (i, total, path)
            self.status.setText(self.status.fontMetrics().elidedText(
                text, Qt.ElideMiddle, max(self.status.width(), 100)))
            self.status.setToolTip(path)

        def group(self, key, title):
            if key not in self.groups:
                item = QTreeWidgetItem([title, ""])
                self.tree.addTopLevelItem(item)
                self.groups[key] = [item, title, 0]
            entry = self.groups[key]
            entry[2] += 1
            entry[0].setText(0, "%s (%d)" % (entry[1], entry[2]))
            return entry[0]

        # -- Scan -----------------------------------------------------------

        def scan(self):
            folder = self.folder.text().strip()
            if not folder or not os.path.isdir(folder):
                QMessageBox.warning(
                    self, "No folder",
                    "Choose the folder your renamed files are in.")
                return
            if not self.have_tools:
                QMessageBox.warning(
                    self, "MKVToolNix not found",
                    "Point at MKVToolNix with Find MKVToolNix first.")
                return
            self.tree.clear()
            self.groups = {}
            self.plan = []
            self.mode = "scan"
            self.start(Worker("scan", folder))

        def on_result(self, verdict, path, notes):
            if self.mode == "scan":
                if verdict == "change":
                    self.plan.append(path)
                    parent = self.group("change", "Will change")
                elif verdict == "skip":
                    parent = self.group("skip", "Skipped")
                elif verdict == "unreadable":
                    parent = self.group("unreadable", "Could not read")
                else:
                    self.group("fine", "Already right (not listed)")
                    return
            else:
                if verdict == "done":
                    self.group("done", "Changed")
                    return
                parent = self.group("failed", "FAILED")
            # Shown from the chosen folder down; a library's full paths are
            # long enough to push the changes out of view.  The whole path
            # and every change are in the tooltip.
            try:
                shown = os.path.relpath(path, self.folder.text().strip())
            except ValueError:
                shown = path
            item = QTreeWidgetItem(parent, [shown, "; ".join(notes)])
            item.setToolTip(0, path)
            item.setToolTip(1, "\n".join(notes))

        def on_finished(self):
            self.busy(False)
            if self.mode == "scan":
                n = len(self.plan)
                self.status.setText(
                    "Scan finished: %d file(s) would be changed. Nothing has "
                    "been changed yet." % n if n else
                    "Scan finished: nothing needs changing.")
                if "change" in self.groups:
                    self.groups["change"][0].setExpanded(True)
            else:
                done = self.groups.get("done", [None, "", 0])[2]
                failed = self.groups.get("failed", [None, "", 0])[2]
                self.status.setText("Finished: %d changed%s." % (
                    done, ", %d failed" % failed if failed else ""))
                self.plan = []
                self.apply_button.setEnabled(False)

        # -- Apply ----------------------------------------------------------

        def apply(self):
            if not self.plan:
                return
            answer = QMessageBox.question(
                self, "Apply the changes?",
                "Retitle %d file(s)?\n\nOnly the title and the global tags "
                "change; the video, audio, subtitles and chapters are "
                "untouched." % len(self.plan))
            if answer != QMessageBox.Yes:
                return
            self.tree.clear()
            self.groups = {}
            self.mode = "apply"
            self.start(Worker("apply", "", list(self.plan)))

        def closeEvent(self, event):
            if self.thread and self.thread.isRunning():
                self.request_stop()
                self.thread.quit()
                self.thread.wait(5000)
            event.accept()

    app = QApplication.instance() or QApplication(sys.argv)
    window = Window()
    window.show()
    run_gui.window = window         # kept so it is not garbage-collected
    return app.exec()


def main(argv):
    if len(argv) >= 3 and argv[1] in ("--dry-run", "--apply"):
        return run_cli(argv[1][2:], argv[2:])
    if len(argv) > 1:
        print(__doc__)
        return 2
    return run_gui()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
