"""The warning shown when a drive looks too full for what is about to be
written - shared by Save Video, the Joiner, Quick Stream Fix and Trim and
Copy, so every one of them asks the same question the same way.

Never a refusal: the figures are estimates, and the person may be about to
make room.  The Batch Manager has no one to ask, and fails the job instead
(batch/runner.py).
"""

import logging

from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP
from PySide6.QtWidgets import QMessageBox

log = logging.getLogger("snipwright")

_CTX = "FreeSpaceWarning"

# What is about to be written, and what the person is told about it.  A
# save needs room for about twice the finished file while it works; a copy
# or a repair writes one file and needs only its own size.
_HEADLINE = {
    "save": QT_TRANSLATE_NOOP("FreeSpaceWarning",
                              "There may not be enough free space to finish "
                              "this save."),
    "copy": QT_TRANSLATE_NOOP("FreeSpaceWarning",
                              "There may not be enough free space for this "
                              "copy."),
    "repair": QT_TRANSLATE_NOOP("FreeSpaceWarning",
                                "There may not be enough free space for the "
                                "repaired copy Quick Stream Fix makes."),
}
_ADVICE = {
    "save": QT_TRANSLATE_NOOP("FreeSpaceWarning",
                              "A save needs room for about twice the finished "
                              "file while it works. Free some space or choose "
                              "another folder - or set a Working folder on "
                              "another drive in Settings > Maintenance, so the "
                              "output drive only needs room for the finished "
                              "file."),
    "copy": QT_TRANSLATE_NOOP("FreeSpaceWarning",
                              "Free some space or choose another folder."),
    "repair": QT_TRANSLATE_NOOP("FreeSpaceWarning",
                                "The repaired copy is about the size of the "
                                "recording, and is written to the working "
                                "folder. Free some space there, or choose a "
                                "Working folder on another drive in Settings > "
                                "Maintenance."),
}
_GO = {
    "save": QT_TRANSLATE_NOOP("FreeSpaceWarning", "Save Anyway"),
    "copy": QT_TRANSLATE_NOOP("FreeSpaceWarning", "Copy Anyway"),
    "repair": QT_TRANSLATE_NOOP("FreeSpaceWarning", "Repair Anyway"),
}


# Marked here because lupdate only reads tr() and QT_TRANSLATE_NOOP - a
# string handed straight to _tr() never reaches the .ts files.
_DRIVE_LINE = QT_TRANSLATE_NOOP(
    "FreeSpaceWarning",
    "%(folder)s has %(free)s free, and this needs about %(need)s.")
_TITLE = QT_TRANSLATE_NOOP("FreeSpaceWarning", "Not enough free space")


def _tr(text):
    return QCoreApplication.translate(_CTX, text)


def confirm_room(parent, short, what="save"):
    """Warn when `short` (utils.free_space's list of (folder, needed, free))
    is not empty.  Returns True to go ahead - nothing short, or the person
    chose to carry on anyway."""
    if not short:
        return True
    loc = parent.locale() if parent is not None else None

    def size(num):
        value = num / (1024.0 ** 3)
        shown = loc.toString(value, "f", 1) if loc is not None \
            else "%.1f" % value
        return "%s GB" % shown

    lines = [
        _tr(_DRIVE_LINE) % {"folder": folder, "free": size(free), "need": size(need)}
        for folder, need, free in short]
    text = (_tr(_HEADLINE[what]) + "\n\n" + "\n".join(lines) + "\n\n"
            + _tr(_ADVICE[what]))
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle(_tr(_TITLE))
    box.setText(text)
    anyway = box.addButton(_tr(_GO[what]), QMessageBox.AcceptRole)
    cancel = box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(cancel)
    box.exec()
    if box.clickedButton() is anyway:
        log.info("Free space looked short; carrying on as asked (%s).", what)
        return True
    log.info("Free space looked short; the %s was not started.", what)
    return False
