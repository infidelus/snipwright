"""General page: the editor's interface basics."""

from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QLabel,
                               QPushButton, QSpinBox)

from ui.settings_pages import SettingsPage
from ui.settings_widgets import hint
from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication

# The picture type (I/P/B) display is set from View > Show Picture Type only;
# it used to be here as well, the same setting in two places.

_EDIT_MODE_OPTIONS = [
    (QT_TRANSLATE_NOOP("Settings", "Cut Mode"), "cut"),
    (QT_TRANSLATE_NOOP("Settings", "Scene Mode"), "scene"),
]

_THEME_OPTIONS = [
    (QT_TRANSLATE_NOOP("Settings", "Follow system"), "system"),
    (QT_TRANSLATE_NOOP("Settings", "Light"), "light"),
    (QT_TRANSLATE_NOOP("Settings", "Dark"), "dark"),
    (QT_TRANSLATE_NOOP("Settings", "Modern (follow system)"), "modern-system"),
    (QT_TRANSLATE_NOOP("Settings", "Modern Light"), "modern-light"),
    (QT_TRANSLATE_NOOP("Settings", "Modern Dark"), "modern-dark"),
]


class GeneralPage(SettingsPage):
    TITLE = QT_TRANSLATE_NOOP("Settings", "General")

    def build(self):
        s = self._settings()

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel(self.tr("Editing mode:")))
        self._edit_mode = QComboBox()
        for label_text, _val in _EDIT_MODE_OPTIONS:
            self._edit_mode.addItem(
                QCoreApplication.translate("Settings", label_text))
        current_mode = s.get("edit_mode", "cut")
        for i, (_label, val) in enumerate(_EDIT_MODE_OPTIONS):
            if val == current_mode:
                self._edit_mode.setCurrentIndex(i)
                break
        mode_row.addStretch(1)
        mode_row.addWidget(self._edit_mode)
        self.add_layout(mode_row)
        self.add(hint(
            self.tr("Cut Mode starts with the whole programme selected and you cut "
            "the unwanted parts out of it. Scene Mode starts with nothing selected "
            "and you mark the parts you want to keep. Switching updates the buttons "
            "and scene list at once; the next video you open starts in the new mode.")
        ))

        self._show_tooltips = QCheckBox(self.tr("Show tooltips in the editor window"))
        self._show_tooltips.setChecked(s.get("show_tooltips", True))
        self.add(self._show_tooltips)
        self.add(hint(
            self.tr("Hover hints on the editor's buttons, time boxes and Charms bar. "
            "Turn off once you know the controls. Tooltips in other windows, "
            "which often carry information, still show.")
        ))

        # Opt-in and off by default: most people never need it, since the
        # saved video joins exactly where the markers are.  Requested by a
        # user who wanted to watch a join before saving.
        self._play_across_join = QCheckBox(self.tr('Offer "Play across join"'))
        self._play_across_join.setChecked(bool(s.get("play_across_join", False)))
        self.add(self._play_across_join)
        self.add(hint(
            self.tr("Adds \"Play across join\" to the scene list's right-click "
            "menu. It plays the recording from 3 seconds before a join to 3 "
            "seconds after it, skipping the part you have removed, so you can "
            "check the programme carries on at the right frame.")
        ))

        # The "Don't ask again" in that question turns this off; this is how
        # it is turned back on.
        self._confirm_edge = QCheckBox(
            self.tr("Ask before a scene running to the start or end replaces "
                    "others"))
        self._confirm_edge.setChecked(bool(s.get("confirm_edge_scene", True)))
        self.add(self._confirm_edge)
        self.add(hint(
            self.tr("Mark In alone runs the selection to the end, and Mark Out "
            "alone from the start, as in VideoReDo. In Scene Mode this asks "
            "before such a scene replaces others.")
        ))

        self._notify_batch = QCheckBox(
            self.tr("Notify me when a batch finishes"))
        self._notify_batch.setChecked(s.get("notify_batch_done", True))
        self.add(self._notify_batch)
        self.add(hint(
            self.tr("A desktop notification when the Batch Manager runs out of "
            "jobs, or finishes stopping after you asked it to - with how many "
            "were done, need review or failed. It arrives even if the Batch "
            "Manager window is closed.")
        ))

        self._jump_small = QSpinBox()
        self._jump_medium = QSpinBox()
        self._jump_large = QSpinBox()

        for spin, key, default, label in (
                (self._jump_small, "jump_small_seconds", 10,
                 self.tr("Short skip (keyboard only):")),
                (self._jump_medium, "jump_medium_seconds", 30,
                 self.tr("Medium skip (inner buttons):")),
                (self._jump_large, "jump_large_seconds", 120,
                 self.tr("Long skip (outer buttons):")),
        ):
            spin.setRange(1, 3600)
            spin.setSuffix(self.tr(" seconds"))
            spin.setValue(int(self._settings().get(key, default)))
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addStretch(1)
            row.addWidget(spin)
            self.add_layout(row)

        reset_row = QHBoxLayout()
        reset_row.addStretch(1)
        reset_jumps = QPushButton(self.tr("Reset skip distances"))
        reset_jumps.clicked.connect(self._reset_jump_distances)
        reset_row.addWidget(reset_jumps)
        self.add_layout(reset_row)

        self.add(hint(
            self.tr("How far the skip controls move through a recording. The buttons' "
            "hover hints update to match. See the User Guide for the keyboard shortcuts "
            "each one uses.")
        ))

        theme_row = QHBoxLayout()
        theme_row.addWidget(QLabel(self.tr("Theme:")))
        self._theme = QComboBox()
        for label_text, _val in _THEME_OPTIONS:
            self._theme.addItem(QCoreApplication.translate("Settings", label_text))
        current_theme = s.get("theme", "system")
        for i, (_label, val) in enumerate(_THEME_OPTIONS):
            if val == current_theme:
                self._theme.setCurrentIndex(i)
                break
        theme_row.addStretch(1)
        theme_row.addWidget(self._theme)
        self.add_layout(theme_row)
        self.add(hint(
            self.tr("Follow the desktop's own colours, or pin a look for Snipwright: "
            "Light or Dark as it has always been, or the Modern look with rounded "
            "controls, more spacing and a blue accent - light or dark to match "
            "the desktop, or pinned to either. The editor's timeline and "
            "thumbnail bars stay dark in every theme. The change applies "
            "straight away.")
        ))

        lang_row = QHBoxLayout()
        lang_row.addWidget(QLabel(self.tr("Language:")))
        self._language = QComboBox()
        from ui.i18n import available_languages
        self._languages = available_languages()
        for _code, display in self._languages:
            self._language.addItem(display)
        current_lang = s.get("language", "en")
        for i, (code, _display) in enumerate(self._languages):
            if code == current_lang:
                self._language.setCurrentIndex(i)
                break
        lang_row.addStretch(1)
        lang_row.addWidget(self._language)
        self.add_layout(lang_row)
        self.add(hint(
            self.tr("The interface language. English is built in; other languages appear "
            "here once their translation file is added to the translations "
            "folder. Takes effect after a restart.")
        ))

        self._restore_size_btn = QPushButton(self.tr("Restore default window size"))
        self._restore_size_btn.clicked.connect(self._ctx.restore_window_size)
        self.add(self._restore_size_btn)
        self.add(hint(self.tr("Un-maximise and reset the window to its default size.")))

    def _reset_jump_distances(self):
        """Put the three skip distances back to 10 / 30 / 120 seconds."""
        self._jump_small.setValue(10)
        self._jump_medium.setValue(30)
        self._jump_large.setValue(120)

    def save(self, config):
        settings = config.setdefault("settings", {})
        settings["edit_mode"] = _EDIT_MODE_OPTIONS[
            self._edit_mode.currentIndex()
        ][1]
        settings["show_tooltips"] = self._show_tooltips.isChecked()
        settings["play_across_join"] = self._play_across_join.isChecked()
        settings["notify_batch_done"] = self._notify_batch.isChecked()
        settings["confirm_edge_scene"] = self._confirm_edge.isChecked()
        settings["jump_small_seconds"] = self._jump_small.value()
        settings["jump_medium_seconds"] = self._jump_medium.value()
        settings["jump_large_seconds"] = self._jump_large.value()
        settings["theme"] = _THEME_OPTIONS[self._theme.currentIndex()][1]
        settings["language"] = self._languages[self._language.currentIndex()][0]

