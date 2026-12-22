"""Maintenance page: cached data, direct config editing, and reset."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QSpinBox, QComboBox, QRadioButton,
    QButtonGroup, QLineEdit, QFileDialog,
)

from ui.settings_pages import SettingsPage
from ui.settings_widgets import hint
from ui.settings_pages.files import _divider
from PySide6.QtCore import QT_TRANSLATE_NOOP


class MaintenancePage(SettingsPage):
    TITLE = QT_TRANSLATE_NOOP("Settings", "Maintenance")

    def build(self):
        s = self._settings()

        self._build_update_check()

        self.add(_divider())
        self.add(QLabel(self.tr("Working folder")))
        self._build_working_copies()

        cache_row = QHBoxLayout()
        cache_row.addWidget(QLabel(self.tr("Delete cached data older than")))
        self._cache_age = QSpinBox()
        self._cache_age.setRange(0, 3650)
        self._cache_age.setSuffix(self.tr(" days"))
        self._cache_age.setSpecialValueText(self.tr("never"))  # value 0
        self._cache_age.setValue(int(s.get("cache_max_age_days", 30)))
        cache_row.addWidget(self._cache_age)
        cache_row.addStretch(1)

        clear_btn = QPushButton(self.tr("Delete now"))
        clear_btn.clicked.connect(self._ctx.clear_cache)
        cache_row.addWidget(clear_btn)
        self.add_layout(cache_row)
        self.add(hint(
            self.tr("Cached frame indices and Quick Stream Fix records for files you "
            "haven't opened in this long are removed at startup. Set to 0 "
            "(never) to keep them indefinitely.")
        ))

        # Renamer match cache - separate age limit (it defaults to "never",
        # since renamer matches are usually worth keeping).
        rn_row = QHBoxLayout()
        rn_row.addWidget(QLabel(self.tr("Delete remembered renamer matches older than")))
        self._renamer_age = QSpinBox()
        self._renamer_age.setRange(0, 3650)
        self._renamer_age.setSuffix(self.tr(" days"))
        self._renamer_age.setSpecialValueText(self.tr("never"))
        self._renamer_age.setValue(int(s.get("renamer_cache_max_age_days", 0)))
        rn_row.addWidget(self._renamer_age)
        rn_row.addStretch(1)
        clear_rn = QPushButton(self.tr("Delete now"))
        clear_rn.clicked.connect(self._clear_renamer_cache)
        rn_row.addWidget(clear_rn)
        self.add_layout(rn_row)
        self.add(hint(
            self.tr("The TV and film renamer remember each TMDB/IMDb match so they "
            "don't look it up again. These are kept in their own file; purge "
            "old ones here, or set to 0 (never) to keep them indefinitely.")
        ))

        edit_row = QHBoxLayout()
        edit_cfg = QPushButton(self.tr("Edit config.json"))
        edit_cfg.setFocusPolicy(Qt.NoFocus)
        edit_cfg.clicked.connect(self._ctx.edit_config)
        edit_row.addWidget(edit_cfg)
        edit_row.addStretch(1)
        self.add_layout(edit_row)
        self.add(hint(
            self.tr("Edit every setting directly as text - including the keyboard "
            "shortcuts, which have no controls of their own here. Changes "
            "apply as soon as you save, and any clashing keys are flagged then.")
        ))

        restore_row = QHBoxLayout()
        restore = QPushButton(self.tr("Restore Default Settings"))
        restore.setFocusPolicy(Qt.NoFocus)
        restore.clicked.connect(self._ctx.restore_defaults)
        restore_row.addWidget(restore)
        restore_row.addStretch(1)
        self.add_layout(restore_row)
        self.add(hint(
            self.tr("Reset every setting - paths, options and keyboard shortcuts - "
            "back to its default. Your recordings and projects aren't affected.")
        ))

    def _clear_renamer_cache(self):
        from PySide6.QtWidgets import QMessageBox
        from addons.match_cache import clear as clear_renamer_cache
        clear_renamer_cache(self._config)
        QMessageBox.information(
            self, self.tr("Renamer cache cleared"),
            self.tr("The remembered renamer matches have been deleted."))

    def _build_update_check(self):
        """Whether - and how often - to ask GitHub about new releases."""
        s = self._settings()
        row = QHBoxLayout()
        row.addWidget(QLabel(self.tr("Check for new versions:")))
        self._update_check = QComboBox()
        for value, label in (("off", self.tr("Never")),
                             ("daily", self.tr("Daily")),
                             ("weekly", self.tr("Weekly")),
                             ("monthly", self.tr("Monthly"))):
            self._update_check.addItem(label, value)
        idx = self._update_check.findData(s.get("update_check", "off"))
        self._update_check.setCurrentIndex(max(0, idx))
        row.addWidget(self._update_check)
        row.addStretch(1)
        check_now = QPushButton(self.tr("Check now"))
        check_now.clicked.connect(self._check_now)
        row.addWidget(check_now)
        self.add_layout(row)
        self.add(hint(self.tr(
            "Asks GitHub whether a newer Snipwright has been released and tells "
            "you if there is one. Nothing is downloaded or installed - only the "
            "public list of releases is read. Set to Never to disable automatic "
            "checks; a manual check can always be made with the Check now "
            "button."
        )))

    def _build_working_copies(self):
        """Quick Stream Fix working copies: how much space, and how to clear it.

        With the default choice Snipwright removes each one once a save has
        been made from it, so the figure is mostly for reassurance and for
        copies left behind by a crash - but on Windows, where the temp folder
        is never cleared automatically, being able to see it matters.
        """
        import tempfile
        from utils.qsf_temp import temp_dir, working_mode
        from ui.settings_widgets import native_path

        # Where they go.  Retention does not solve the problem this does:
        # deleting copies afterwards is no help when one copy needs more room
        # than the drive has, and a working copy is a full remux of the source.
        # Raised by a user whose Windows system drive filled up mid-repair.
        # A choice of two, as VideoReDo had: Automatic is how Snipwright has
        # always worked, Use folder sends Quick Stream Fix, the Joiner and
        # every save's working files to one place.  Saves never go to the
        # system temporary folder - on Linux that is often held in memory.
        s = self._settings()
        self._wf_auto = QRadioButton(self.tr("Automatic"))
        self._wf_use = QRadioButton(self.tr("Use folder:"))
        group = QButtonGroup(self)
        group.addButton(self._wf_auto)
        group.addButton(self._wf_use)
        self.add(self._wf_auto)
        self.add(hint(self.tr(
            "Quick Stream Fix and the Joiner use the system temporary folder "
            "(%s), and a save works in the folder it is saving to.")
            % native_path(tempfile.gettempdir())))

        use_row = QHBoxLayout()
        use_row.addWidget(self._wf_use)
        self._qsf_dir = QLineEdit(native_path(s.get("qsf_temp_dir", "") or ""))
        use_row.addWidget(self._qsf_dir, 1)
        self._wf_browse = QPushButton(self.tr("Browse…"))
        self._wf_browse.setFocusPolicy(Qt.NoFocus)
        self._wf_browse.clicked.connect(self._browse_working_folder)
        use_row.addWidget(self._wf_browse)
        self.add_layout(use_row)
        self.add(hint(self.tr(
            "Quick Stream Fix, the Joiner and every save do their work here, "
            "and only the finished file is written to the output folder - so "
            "the output drive needs room for the finished file alone, rather "
            "than about twice that. A drive with plenty of room is worth "
            "choosing; a fast local one also speeds saves to a network "
            "share. If the folder goes missing or cannot be written to, "
            "Automatic is used instead."
        )))

        if working_mode(s) == "folder":
            self._wf_use.setChecked(True)
        else:
            self._wf_auto.setChecked(True)
        self._wf_use.toggled.connect(self._working_mode_changed)
        self._working_mode_changed(self._wf_use.isChecked())

        row = QHBoxLayout()
        self._qsf_label = QLabel()
        row.addWidget(self._qsf_label)
        row.addStretch(1)
        open_btn = QPushButton(self.tr("Open folder"))
        open_btn.setToolTip(temp_dir())
        open_btn.clicked.connect(self._open_temp_folder)
        row.addWidget(open_btn)
        del_btn = QPushButton(self.tr("Delete now"))
        del_btn.clicked.connect(self._delete_working_copies)
        row.addWidget(del_btn)
        self.add_layout(row)
        # What happens to them (2.20.15, GitHub #21).  An age of 0 used to
        # be the only way to keep them; that is now Keep until I delete them,
        # and the age box starts at 1.
        from utils.qsf_temp import (cleanup_mode, CLEANUP_AFTER_SAVE,
                                    CLEANUP_DAYS, CLEANUP_KEEP)
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel(self.tr("Working copies:")))
        self._qsf_mode = QComboBox()
        for value, label in (
                (CLEANUP_AFTER_SAVE, self.tr("Delete after a successful save")),
                (CLEANUP_DAYS, self.tr("Keep for a number of days")),
                (CLEANUP_KEEP, self.tr("Keep until I delete them"))):
            self._qsf_mode.addItem(label, value)
        self._qsf_mode.setCurrentIndex(max(0, self._qsf_mode.findData(
            cleanup_mode(self._settings()))))
        mode_row.addWidget(self._qsf_mode)
        mode_row.addStretch(1)
        self.add_layout(mode_row)
        self.add(hint(self.tr(
            "Repairing a recording with Quick Stream Fix writes a working copy "
            "to the folder above, and the editor cuts that copy. Delete after "
            "a successful save removes it once the editor or the Batch Manager "
            "has saved from it and nothing else needs it; a copy that was "
            "never saved from goes when it reaches the age below. Keep for a "
            "number of days keeps every copy until that age, so you can come "
            "back to a recording later. Anything still in use is never "
            "deleted."
        )))

        age_row = QHBoxLayout()
        age_row.addWidget(QLabel(self.tr("Delete leftovers older than")))
        self._qsf_age = QSpinBox()
        self._qsf_age.setRange(1, 365)
        self._qsf_age.setSuffix(self.tr(" days"))
        try:
            days = int(self._settings().get("qsf_temp_max_age_days", 7))
        except (TypeError, ValueError):
            days = 7
        self._qsf_age.setValue(days if days > 0 else 7)
        self._qsf_age.setToolTip(self.tr(
            "Checked at startup and every hour while Snipwright is open. "
            "Anything still in use is never deleted - open in the editor, "
            "being saved, or needed by a job waiting in the batch queue."
        ))
        age_row.addWidget(self._qsf_age)
        age_row.addStretch(1)
        self.add_layout(age_row)
        self._qsf_mode.currentIndexChanged.connect(self._qsf_mode_changed)
        self._qsf_mode_changed()

        self._refresh_working_copies()

    def _qsf_mode_changed(self, *_args):
        from utils.qsf_temp import CLEANUP_KEEP
        self._qsf_age.setEnabled(self._qsf_mode.currentData() != CLEANUP_KEEP)

    def _working_mode_changed(self, use):
        self._qsf_dir.setEnabled(use)
        self._wf_browse.setEnabled(use)

    def _browse_working_folder(self):
        import os
        from ui.settings_widgets import native_path
        start = self._qsf_dir.text().strip() or os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(
            self, self.tr("Choose folder"), start)
        if chosen:
            self._qsf_dir.setText(native_path(chosen))

    def _refresh_working_copies(self):
        from utils.qsf_temp import list_working_copies, human_size
        rows = list_working_copies()
        if not rows:
            self._qsf_label.setText(self.tr("No working copies on disk."))
            return
        total = sum(r[1] for r in rows)
        self._qsf_label.setText(
            self.tr("%d working copy/copies using %s")
            % (len(rows), human_size(total, shown=True))
        )

    def _open_temp_folder(self):
        from utils.qsf_temp import temp_dir
        from utils.open_path import open_path
        open_path(temp_dir())

    def _delete_working_copies(self):
        from PySide6.QtWidgets import QMessageBox
        from utils.qsf_temp import (list_working_copies, delete, human_size)

        rows = list_working_copies()
        if not rows:
            QMessageBox.information(
                self, self.tr("Working copies"),
                self.tr("There are no working copies to delete."))
            return
        total = sum(r[1] for r in rows)
        if QMessageBox.question(
                self, self.tr("Working copies"),
                self.tr("Delete %d working copy/copies, freeing %s?\n\n"
                        "Anything still in use is skipped - open in the editor, "
                        "being exported, or needed by a queued batch job.")
                % (len(rows), human_size(total, shown=True)),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No) != QMessageBox.Yes:
            return

        # Protect exactly what the automatic sweep protects: the open
        # recording, anything a background export is reading, and anything a
        # queued batch job points at.
        keep = []
        from PySide6.QtWidgets import QApplication
        for w in QApplication.topLevelWidgets():
            getter = getattr(w, "_in_use_paths", None)
            if callable(getter):
                try:
                    keep.extend(getter())
                except Exception:
                    pass

        gone, freed = delete([r[0] for r in rows], keep=keep)
        self._refresh_working_copies()
        QMessageBox.information(
            self, self.tr("Working copies"),
            self.tr("Deleted %d file(s), freeing %s.") % (gone, human_size(freed, shown=True)))

    def _check_now(self):
        win = self.window()
        parent = win.parent() if win is not None else None
        target = parent if hasattr(parent, "check_for_updates") else None
        if target is None:
            from PySide6.QtWidgets import QApplication
            for w in QApplication.topLevelWidgets():
                if hasattr(w, "check_for_updates"):
                    target = w
                    break
        if target is not None:
            target.check_for_updates(manual=True)

    def save(self, config):
        settings = config.setdefault("settings", {})
        settings["update_check"] = self._update_check.currentData()
        folder = self._qsf_dir.text().strip()
        settings["qsf_temp_dir"] = folder
        # Use folder with no folder named is Automatic, said honestly.
        settings["working_folder_mode"] = (
            "folder" if self._wf_use.isChecked() and folder else "auto")
        settings["qsf_cleanup"] = self._qsf_mode.currentData()
        settings["qsf_temp_max_age_days"] = self._qsf_age.value()
        settings["cache_max_age_days"] = self._cache_age.value()
        settings["renamer_cache_max_age_days"] = self._renamer_age.value()
