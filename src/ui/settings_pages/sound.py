"""Sound page: lining the preview's sound up with its picture."""

import sys

from PySide6.QtCore import QT_TRANSLATE_NOOP
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QSpinBox

from ui.settings_pages import SettingsPage
from ui.settings_widgets import hint


class SoundPage(SettingsPage):
    TITLE = QT_TRANSLATE_NOOP("Settings", "Sound")

    def build(self):
        s = self._settings()

        # Linux only: the delay is read through the sound server's own
        # interface (utils/sound_delay.py), which Windows does not have.
        self._allow_delay = None
        if sys.platform.startswith("linux"):
            self._allow_delay = QCheckBox(
                self.tr("Allow for the sound device's delay"))
            self._allow_delay.setChecked(bool(s.get("allow_output_delay",
                                                    True)))
            self.add(self._allow_delay)
            self.add(hint(
                self.tr("Sound takes a moment to get from Snipwright through "
                "the sound system to your speakers or headphones. With this "
                "on, Snipwright asks the sound system how long that is each "
                "time you press Play and holds the picture back to match, as "
                "video players do. The delay depends on your sound device and "
                "on what else is playing.")
            ))

        row = QHBoxLayout()
        row.addWidget(QLabel(self.tr("Sound timing adjustment:")))
        self._offset = QSpinBox()
        self._offset.setRange(-2000, 2000)
        self._offset.setSingleStep(10)
        self._offset.setSuffix(self.tr(" ms"))
        try:
            self._offset.setValue(int(s.get("audio_latency_ms", 0)))
        except (TypeError, ValueError):
            self._offset.setValue(0)
        self._offset.setMaximumWidth(110)
        row.addWidget(self._offset)
        row.addStretch(1)
        self.add_layout(row)
        self.add(hint(
            self.tr("If the sound in the preview still seems out of step with "
            "the picture, move it here. A positive number makes the sound "
            "earlier, a negative one later; 0 leaves it alone. Only the "
            "preview is affected - saved videos are never changed by this.")
        ))

    def save(self, config):
        settings = config.setdefault("settings", {})
        settings["audio_latency_ms"] = self._offset.value()
        if self._allow_delay is not None:
            settings["allow_output_delay"] = self._allow_delay.isChecked()
