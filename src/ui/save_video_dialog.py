"""The Save Video dialog: pick an output profile from a list and a file, then
save - a single click-and-save flow modelled on VideoReDo's, replacing the
older "choose a format from a dropdown, then a separate file picker" path.

The profile list, model and persistence live in ``addons.output_profiles``;
this dialog just presents the enabled profiles, lets the user pick one and a
destination, and opens the Profile Options manager via its button.
"""

import os

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QMenu,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from addons.output_profiles import default_profiles, load_profiles, shown_name


class SaveVideoDialog(QDialog):
    """Pick an output profile and a destination file in one step."""

    def __init__(self, config, suggested_path, source_ext, parent=None,
                 default_container=None, sample_source="",
                 preselect_profile=None, protected=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Save Video"))
        self.setMinimumWidth(640)
        self.setMinimumHeight(460)

        self.config = config
        self._sample_source = sample_source
        # Files this save must never write over: the recording being cut, by
        # default, or every source of a join.  See utils/same_file.py.
        self._protected = list(protected if protected is not None
                               else [sample_source])
        from utils.media_ext import writable_extension
        self._source_ext = writable_extension(source_ext)
        self._preselect_container = default_container
        # Exact profile name to preselect (used after a QSF reload to restore
        # the profile the user had already chosen).  Falls back to container
        # matching when None or when the named profile is no longer present.
        self._preselect_profile = preselect_profile
        self._result_path = None
        self._result_profile = None
        # A one-off, in-memory edit of the chosen profile for this export only.
        # It's never saved, so built-in profiles are left untouched and revert
        # the next time the dialog opens.
        self._override_profile = None
        # True while the favourites filter is being changed by the code rather
        # than by the user; see _show_all_quietly.
        self._auto_fav = False

        # The directory + base name we build auto-suggestions from.  We use the
        # name as-is (no stripping - "(2011)" is a year, not a dedup suffix);
        # _apply_profile_path always rebuilds from this clean base before
        # de-duplicating, so nothing compounds.
        self._directory = os.path.dirname(suggested_path or "")
        self._base_stem = os.path.splitext(os.path.basename(suggested_path or ""))[0]
        # Once the user types a path or picks one, we stop auto-rewriting it.
        self._user_edited = False

        layout = QVBoxLayout(self)

        # --- output file --------------------------------------------------
        layout.addWidget(QLabel(self.tr("Output File")))
        file_row = QHBoxLayout()
        self.file_edit = QLineEdit(suggested_path or "")
        self.file_edit.textEdited.connect(self._on_path_edited)
        file_row.addWidget(self.file_edit, 1)
        # Favourite folders: one click to send this export to a folder the user
        # keeps a series in, without walking the file browser to get there.  The
        # file name is left alone - only the directory changes.
        self._fav_btn = QPushButton(self.tr("Folders"))
        self._fav_btn.setToolTip(self.tr(
            "Send this export to one of your favourite folders."
            "<br>Set them up under Settings \u2192 Files & folders."
        ))
        self._fav_menu = QMenu(self._fav_btn)
        self._fav_btn.setMenu(self._fav_menu)
        self._build_favourites_menu()
        file_row.addWidget(self._fav_btn)

        select_btn = QPushButton(self.tr("Select File"))
        select_btn.clicked.connect(self._select_file)
        file_row.addWidget(select_btn)
        layout.addLayout(file_row)

        # --- selected profile name + Profile Options ----------------------
        layout.addWidget(QLabel(self.tr("Profile")))
        prof_row = QHBoxLayout()
        self.profile_field = QLineEdit()
        self.profile_field.setReadOnly(True)
        prof_row.addWidget(self.profile_field, 1)
        self.options_btn = QPushButton(self.tr("Profile Options\u2026"))
        self.options_btn.setToolTip(
            self.tr("Tweak the selected profile for this export only - the change isn't "
            "saved, so built-in profiles revert next time.  Manage and save "
            "profiles permanently from Tools \u2192 Manage Profiles.")
        )
        self.options_btn.clicked.connect(self._edit_for_export)
        prof_row.addWidget(self.options_btn)
        layout.addLayout(prof_row)

        # --- profile list -------------------------------------------------
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            [self.tr("Profile"), self.tr("Codec"), self.tr("Container"), self.tr("Output Mode")]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for c in (1, 2, 3):
            header.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.itemDoubleClicked.connect(lambda _i: self._accept())
        layout.addWidget(self.table, 1)

        # --- favourites filter + buttons ----------------------------------
        bottom = QHBoxLayout()
        self.fav_only = QCheckBox(self.tr("Favourites Only"))
        # The user's own choice, remembered across sessions.  Set before the
        # signal is connected so restoring it is not mistaken for a change.
        self.fav_only.setChecked(bool(
            (config or {}).get("save_video", {}).get("favourites_only", True)))
        self.fav_only.toggled.connect(self._on_fav_toggled)
        bottom.addWidget(self.fav_only)
        bottom.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).clicked.connect(self._accept)
        buttons.rejected.connect(self.reject)
        bottom.addWidget(buttons)
        layout.addLayout(bottom)

        self._reload_profiles()

    # -- profiles -----------------------------------------------------------
    def _reload_profiles(self, keep_name=None):
        """(Re)load the enabled profiles from config and refill the list."""
        loaded = [p for p in load_profiles(self.config) if p.enabled]
        if not loaded:
            loaded = load_profiles(self.config) or default_profiles()
        self._profiles = loaded
        # On the first load, honour an exact profile preselection (from a QSF
        # reload) if that profile still exists; otherwise fall back to
        # container matching.
        if keep_name is None and self._preselect_profile and any(
                p.name == self._preselect_profile for p in self._profiles):
            keep_name = self._preselect_profile
        # If favourites-only would hide the profile we want preselected, show all.
        want_name = keep_name
        if want_name is not None and not any(
                p.favourite and p.name == want_name for p in self._profiles):
            self._show_all_quietly()
        elif (self._preselect_container is not None and not any(
                p.favourite and p.container == self._preselect_container
                for p in self._profiles)):
            self._show_all_quietly()
        self._fill_table(keep_name=keep_name)

    def _on_fav_toggled(self, checked):
        """The user ticked or unticked the filter: remember it and refill."""
        if not self._auto_fav:
            from config.loader import save_config

            self.config.setdefault("save_video", {})["favourites_only"] = \
                bool(checked)
            try:
                save_config(self.config)
            except Exception:
                pass          # a preference that won't save is not an error
        # Keep the profile the user had chosen.  This used to refill with no
        # selection, so ticking or unticking the box jumped the list to its
        # first row ("Match Source") whatever had been picked.  If the chosen
        # profile is hidden by the filter, the first one left with the same
        # container is the nearest thing: an MKV choice stays MKV.
        current = self._selected_profile()
        override = self._override_profile
        self._fill_table(
            keep_name=current.name if current else None,
            keep_container=current.container if current else None)
        # A one-off edit belongs to the profile it was made from, so it
        # survives the filter changing as long as that profile is still the
        # one selected - refilling the list reselects it, which on its own
        # would discard the edit.
        now = self._selected_profile()
        if (override is not None and current is not None and now is not None
                and now.name == current.name):
            self._override_profile = override
            self.profile_field.setText(
                self.tr("%s  \u2014  edited for this export") % shown_name(now))
            self._apply_profile_path(override)

    def _show_all_quietly(self):
        """Drop the favourites filter so a preselected profile is visible.

        Deliberately NOT recorded as the user's choice.  Preselecting a
        profile that is not a favourite has to unhide it, and when that was
        left to the ordinary toggle the filter came back unticked every time
        afterwards - which looked as though the setting had been remembered
        when nobody had chosen it.
        """
        self._auto_fav = True
        try:
            self.fav_only.setChecked(False)
        finally:
            self._auto_fav = False

    def _edit_for_export(self):
        """Edit a copy of the selected profile for this export only.

        The copy is held in memory and used for the export; it's never written
        back, so built-in profiles stay at their defaults and a later export
        starts from the saved profile again."""
        from ui.profile_manager_dialog import ProfileEditDialog

        base = self._effective_profile()
        if base is None:
            QMessageBox.information(self, self.tr("Save Video"), self.tr("Please choose a profile."))
            return
        dlg = ProfileEditDialog(
            base.copy(), self, sample_source=self._sample_source
        )
        if dlg.exec() != QDialog.Accepted:
            return
        edited = dlg.result()
        # Keep the list-meta from the base; it's a transient, non-built-in copy.
        edited.favourite = base.favourite
        edited.enabled = base.enabled
        edited.builtin = False
        self._override_profile = edited
        self.profile_field.setText(
            self.tr("%s  \u2014  edited for this export") % shown_name(base))
        self._apply_profile_path(edited)

    def _effective_profile(self):
        """The profile this export will actually use: the one-off edit if there
        is one, otherwise the selected profile."""
        return self._override_profile or self._selected_profile()

    # -- list ---------------------------------------------------------------
    def _visible_profiles(self):
        if self.fav_only.isChecked():
            favs = [p for p in self._profiles if p.favourite]
            if favs:
                return favs
        return list(self._profiles)

    def _fill_table(self, keep_name=None, keep_container=None):
        rows = self._visible_profiles()
        self.table.setRowCount(len(rows))
        self._row_profiles = rows
        select_row = 0
        matched_container = False
        for i, p in enumerate(rows):
            # Built-in profiles and their labels are stored in English;
            # translate them for display.  User-typed names are left alone.
            def _pl(text):
                return QCoreApplication.translate("ProfileEditor", text)

            shown = _pl(p.name) if p.builtin else p.name
            name = ("\u2605 " if p.favourite else "   ") + shown
            cells = [name, _pl(p.codec_label), _pl(p.container_label),
                     _pl(p.output_mode_label)]
            for c, text in enumerate(cells):
                self.table.setItem(i, c, QTableWidgetItem(text))
            if keep_name is not None and p.name == keep_name:
                select_row = i
            elif (keep_name is None and self._preselect_container
                  and p.container == self._preselect_container
                  and not matched_container):
                # FIRST match, not last.  Without the flag this kept
                # reassigning for every profile sharing the container, so a
                # preselection of "mkv" against a list holding four MKV
                # profiles landed on the bottom one - "4:3 Aspect MKV" rather
                # than "Matroska MKV".  Container alone cannot identify a
                # profile, so the first in the list is the only defensible
                # choice; an exact name comes in through keep_name above.
                select_row = i
                matched_container = True
        # The named profile is not in the list (the filter hides it): fall
        # back to the first one with the same container.
        if (keep_name is not None and keep_container is not None
                and not any(p.name == keep_name for p in rows)):
            for i, p in enumerate(rows):
                if p.container == keep_container:
                    select_row = i
                    break
        if rows:
            self.table.selectRow(select_row)

    def _selected_profile(self):
        rows = getattr(self, "_row_profiles", [])
        idx = self.table.currentRow()
        if 0 <= idx < len(rows):
            return rows[idx]
        return None

    def _on_selection_changed(self):
        # Picking a different profile discards any one-off edit tied to the old
        # selection.
        self._override_profile = None
        p = self._selected_profile()
        if p is None:
            return
        self.profile_field.setText(shown_name(p))
        self._apply_profile_path(p)

    def _on_path_edited(self, _text):
        # The user has taken control of the filename - stop auto-rewriting it.
        self._user_edited = True

    def _apply_profile_path(self, profile):
        """Update the output file for the selected profile.

        For an auto-suggested name we rebuild it from the clean base in the
        profile's default directory (or the export folder) and de-duplicate so
        an existing file gets a " (2)".  Once the user has chosen a path
        themselves we leave it alone, only keeping the extension in step with
        the container."""
        ext = profile.extension(self._source_ext)
        if self._user_edited:
            path = self.file_edit.text().strip()
            if path:
                root, _ = os.path.splitext(path)
                self.file_edit.setText(root + ext)
            return
        directory = profile.output_dir or self._directory
        path = os.path.normpath(os.path.join(directory, self._base_stem + ext))
        self.file_edit.setText(self._dedup(path))

    def _dedup(self, path):
        """Return path unchanged if free, else the same name with the lowest
        " (N)" suffix that doesn't already exist."""
        if not os.path.exists(path):
            return path
        directory, fname = os.path.split(path)
        stem, ext = os.path.splitext(fname)
        n = 2
        while True:
            candidate = os.path.join(directory, "%s (%d)%s" % (stem, n, ext))
            if not os.path.exists(candidate):
                return candidate
            n += 1

    # -- file ---------------------------------------------------------------
    def _favourite_folders(self):
        paths = self.config.get("paths", {}).get("favourite_folders", [])
        return [p for p in paths if isinstance(p, str) and p.strip()]

    def _build_favourites_menu(self):
        """Fill the Folders menu.

        Folders that no longer exist are shown but disabled rather than hidden -
        a drive that isn't mounted is worth seeing, and silently dropping an
        entry looks like the setting was lost.
        """
        self._fav_menu.clear()
        favs = self._favourite_folders()
        if not favs:
            act = self._fav_menu.addAction(
                self.tr("No favourite folders set")
            )
            act.setEnabled(False)
            self._fav_btn.setEnabled(True)
            return
        for folder in favs:
            act = self._fav_menu.addAction(folder)
            if os.path.isdir(folder):
                act.triggered.connect(
                    lambda _checked=False, f=folder: self._use_folder(f)
                )
            else:
                act.setEnabled(False)
                act.setText(self.tr("%s (not available)") % folder)

    def _use_folder(self, folder):
        """Point the output at `folder`, keeping the file name and de-duplicating.

        Marks the path as user-chosen.  setText() does not emit textEdited -
        Qt only raises that for typing - so without this the favourite looks
        like an auto-suggestion and _apply_profile_path() rebuilds it from the
        default folder the next time the profile selection changes.  The
        symptom is a dialog showing the chosen folder while the export lands
        somewhere else entirely.
        """
        current = self.file_edit.text().strip()
        name = os.path.basename(current) if current else ""
        if not name:
            p = self._effective_profile()
            ext = p.extension(self._source_ext) if p else self._source_ext
            name = "%s%s" % (self._base_stem, ext)
        self.file_edit.setText(self._dedup(os.path.join(folder, name)))
        self._user_edited = True

    def _select_file(self):
        p = self._effective_profile()
        ext = p.extension(self._source_ext) if p else self._source_ext
        label = {".mkv": self.tr("Matroska video"),
                 ".mp4": self.tr("MP4 video")}.get(
            ext, self.tr("Transport stream")
        )
        start = self.file_edit.text().strip() or ""
        ext_u = ext.upper()
        ext_globs = ("*%s *%s" % (ext, ext_u)) if ext_u != ext else ("*%s" % ext)
        chosen, _ = QFileDialog.getSaveFileName(
            self, self.tr("Save Video As"), start,
            self.tr("%s (%s);;All files (*)") % (label, ext_globs),
        )
        if not chosen:
            return
        if p and not chosen.lower().endswith(ext.lower()):
            chosen += ext
        self._user_edited = True
        self.file_edit.setText(chosen)

    # -- accept -------------------------------------------------------------
    def _accept(self):
        path = self.file_edit.text().strip()
        profile = self._effective_profile()
        if profile is None:
            QMessageBox.information(self, self.tr("Save Video"), self.tr("Please choose a profile."))
            return
        if not path:
            QMessageBox.information(self, self.tr("Save Video"), self.tr("Please choose an output file."))
            return
        root, ext = os.path.splitext(path)
        want = profile.extension(self._source_ext)
        if ext.lower() != want.lower():
            path = root + want
        # Never over a recording being read: the save would empty it as it
        # read it, then delete it when the cut failed - see utils/same_file.
        from utils.same_file import any_same_file
        if any_same_file(path, self._protected):
            QMessageBox.warning(
                self, self.tr("Save Video"),
                self.tr("%s is the recording being saved from, so it cannot "
                        "be saved over. Choose another name or folder.")
                % os.path.basename(path))
            return
        # Auto-suggested names are de-duplicated already, so this only catches a
        # name the user typed (or picked) that collides with an existing file.
        if os.path.exists(path):
            if QMessageBox.question(
                self, self.tr("Save Video"),
                self.tr("%s already exists.\n\nOverwrite it?")
                % os.path.basename(path),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                return
        # Normalise to the platform's native separators.  The directory can
        # arrive with forward slashes (e.g. stored in config that way, or from
        # Qt, which uses "/" everywhere), which os.path.join then mixes with
        # backslashes on Windows - producing paths like C:/Users/You/Videos\
        # file.mkv.  normpath makes the whole thing consistent (all "\" on
        # Windows, all "/" on Linux) and is a no-op where it's already correct.
        path = os.path.normpath(path)
        self._result_path = path
        self._result_profile = profile
        self.accept()

    def result_path(self):
        return self._result_path

    def result_profile(self):
        return self._result_profile
