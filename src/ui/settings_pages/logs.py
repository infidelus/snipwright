"""Logging page: where logs go, how many to keep, and how chatty they are."""

from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QSpinBox

from ui.settings_pages import SettingsPage
from ui.settings_widgets import PlainFolderRow, hint
from PySide6.QtCore import QT_TRANSLATE_NOOP


class LoggingPage(SettingsPage):
    TITLE = QT_TRANSLATE_NOOP("Settings", "Logging")

    def build(self):
        s = self._settings()
        p = self._paths()

        self._log_row = PlainFolderRow(
            self.tr("Log files:"),
            p.get("log_folder", ""),
            self.tr("(default: %s)") % self._ctx.default_log_folder,
        )
        self.add(self._log_row)

        keep_row = QHBoxLayout()
        keep_row.addWidget(QLabel(self.tr("Number of log files to keep:")))
        self._log_max_files = QSpinBox()
        self._log_max_files.setRange(0, 3650)
        self._log_max_files.setMaximumWidth(90)
        self._log_max_files.setValue(int(s.get("log_max_files", 30)))
        self._log_max_files.setToolTip(
            self.tr("The oldest of the editor's log files beyond this many are deleted "
            "at startup. Set to 0 to keep every log.")
        )
        keep_row.addWidget(self._log_max_files)
        keep_row.addStretch(1)
        self.add_layout(keep_row)
        self.add(hint(
            self.tr("Where the editor writes its per-day log files, and how many it "
            "keeps. The Watcher is a separate application and keeps its own "
            "logs - set those in the Watcher's own settings window.")
        ))

        self._verbose_logging = QCheckBox(self.tr("Verbose logging"))
        self._verbose_logging.setChecked(s.get("verbose_logging", False))
        self.add(self._verbose_logging)
        self.add(hint(
            self.tr("Record extra detail in the log: export diagnostics (including the "
            "cutter's own output), plus playback and scene-selection activity. "
            "Useful for chasing problems; off by default, because those last "
            "two write a line every time you press play or click a scene.")
        ))

    def save(self, config):
        settings = config.setdefault("settings", {})
        settings["log_max_files"] = self._log_max_files.value()
        settings["verbose_logging"] = self._verbose_logging.isChecked()

        paths = config.setdefault("paths", {})
        paths["log_folder"] = self._log_row.folder()
