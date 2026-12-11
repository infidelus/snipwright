"""Files & folders page: opening behaviour and the working folders."""

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QWidget,
)

from ui.settings_pages import SettingsPage
from ui.settings_widgets import PathRow, hint
from PySide6.QtCore import QT_TRANSLATE_NOOP


def _divider():
    line = QFrame()
    line.setFrameShape(QFrame.HLine)
    line.setStyleSheet("color: #3a3d42;")
    return line


class FilesPage(SettingsPage):
    TITLE = QT_TRANSLATE_NOOP("Settings", "Files & folders")

    def build(self):
        s = self._settings()
        p = self._paths()

        self._qsf_on_open = QCheckBox(self.tr("Quick Stream Fix on open"))
        self._qsf_on_open.setChecked(s.get("qsf_on_open", False))
        self.add(self._qsf_on_open)
        self.add(hint(
            self.tr("When enabled, opened files are remuxed first to repair broken "
            "broadcast streams before loading.")
        ))

        self._qsf_no_rewarn = QCheckBox(
            self.tr("Don't warn when re-running Quick Stream Fix")
        )
        self._qsf_no_rewarn.setChecked(s.get("qsf_no_rewarn", False))
        self.add(self._qsf_no_rewarn)
        self.add(hint(
            self.tr("Snipwright remembers files it has already Quick Stream Fixed and "
            "asks before repairing one again. Tick this to skip that prompt.")
        ))

        self.add(_divider())

        self._open_row = PathRow(
            self.tr("Opening videos:"),
            p.get("open_mode", "last"),
            p.get("open_folder", ""),
        )
        self.add(self._open_row)

        self._export_row = PathRow(
            self.tr("Saving videos:"),
            p.get("export_mode", "last"),
            p.get("export_folder", ""),
        )
        self.add(self._export_row)

        self._programme_details = QCheckBox(
            self.tr("Write the programme's title and description into saved "
                    "videos"))
        self._programme_details.setChecked(
            bool(s.get("write_programme_details", True)))
        self.add(self._programme_details)
        self.add(hint(
            self.tr("Taken from the broadcast guide in the recording, for "
            ".mkv and .mp4 files - players show them, and media libraries "
            "can use them when nothing is found online. Recordings without "
            "a guide, and guide text sent in the compressed UK format, are "
            "saved without them.")
        ))

        self._project_row = PathRow(
            self.tr("Project files:"),
            p.get("project_mode", "last"),
            p.get("project_folder", ""),
        )
        self.add(self._project_row)

        self._capture_row = PathRow(
            self.tr("Frame captures:"),
            p.get("capture_mode", "last"),
            p.get("capture_folder", ""),
        )
        self.add(self._capture_row)

        # Which format Save Project writes. A .vprj can be opened in
        # VideoReDo; a .swproj cannot, but records which recording it
        # belongs to and places its cuts by exact frame. Chosen here rather
        # than warned about on every save.
        fmt_row = QWidget()
        fl = QHBoxLayout(fmt_row)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.addWidget(QLabel(self.tr("Project format:")))
        self._project_format = QComboBox()
        self._project_format.addItem(
            self.tr("Snipwright (.swproj)"), "swproj")
        self._project_format.addItem(
            self.tr("VideoReDo (.vprj)"), "vprj")
        current = str(p.get("project_format", "vprj")).lower()
        self._project_format.setCurrentIndex(
            max(0, self._project_format.findData(current)))
        fl.addWidget(self._project_format)
        fl.addStretch(1)
        self.add(fmt_row)
        self.add(hint(
            self.tr("The format Save Project writes. A Snipwright project "
            "records which recording it belongs to and places its cuts on "
            "the exact frames you chose, but VideoReDo cannot open it - "
            "choose VideoReDo if you move projects between the two. Either "
            "kind opens in Snipwright, and Save Project As offers both.")
        ))

        self.add(_divider())

        self.add(QLabel(self.tr("Favourite folders")))
        self.add(hint(
            self.tr("Folders offered under the Folders button when saving a video, "
            "for keeping different series on different drives. Drag to reorder.")
        ))

        self._favs = QListWidget()
        self._favs.setSelectionMode(QListWidget.SingleSelection)
        self._favs.setDragDropMode(QListWidget.InternalMove)
        self._favs.setMaximumHeight(140)
        for folder in p.get("favourite_folders", []) or []:
            if isinstance(folder, str) and folder.strip():
                self._favs.addItem(folder)
        self.add(self._favs)

        row = QWidget()
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        add_btn = QPushButton(self.tr("Add…"))
        add_btn.clicked.connect(self._add_favourite)
        rl.addWidget(add_btn)
        rem_btn = QPushButton(self.tr("Remove"))
        rem_btn.clicked.connect(self._remove_favourite)
        rl.addWidget(rem_btn)
        rl.addStretch(1)
        self.add(row)

    def _add_favourite(self):
        folder = QFileDialog.getExistingDirectory(
            self, self.tr("Add a favourite folder")
        )
        if not folder:
            return
        existing = {self._favs.item(i).text()
                    for i in range(self._favs.count())}
        if folder in existing:
            return
        self._favs.addItem(folder)

    def _remove_favourite(self):
        for item in self._favs.selectedItems():
            self._favs.takeItem(self._favs.row(item))

    def save(self, config):
        settings = config.setdefault("settings", {})
        settings["qsf_on_open"] = self._qsf_on_open.isChecked()
        settings["qsf_no_rewarn"] = self._qsf_no_rewarn.isChecked()
        settings["write_programme_details"] = (
            self._programme_details.isChecked())

        paths = config.setdefault("paths", {})
        paths["favourite_folders"] = [
            self._favs.item(i).text() for i in range(self._favs.count())
        ]
        paths["open_mode"] = self._open_row.mode()
        paths["open_folder"] = self._open_row.folder()
        paths["export_mode"] = self._export_row.mode()
        paths["export_folder"] = self._export_row.folder()
        paths["project_mode"] = self._project_row.mode()
        paths["project_folder"] = self._project_row.folder()
        paths["capture_mode"] = self._capture_row.mode()
        paths["capture_folder"] = self._capture_row.folder()
        paths["project_format"] = self._project_format.currentData() or "vprj"
