"""The Profile Options manager and its editor.

The manager mirrors VideoReDo's "Manage Output Profiles": a list with an enable
checkbox and a favourite star per row, plus Add / Edit / Duplicate / Delete,
reorder, Export / Import (addons/profile_files.py), and Save / Cancel.  It works on a copy of the profile list so Cancel
discards every change; Save persists the whole list.

The editor is scoped to what Snipwright actually uses: name, container, audio
handling (smart copy vs re-encode AAC), display aspect, and a per-profile
default output directory.  Audio and aspect are saved now; the exporter starts
acting on them in the next step.
"""

import os
import tempfile

from PySide6.QtCore import (
    Qt, QTimer, QT_TRANSLATE_NOOP, QCoreApplication, QStandardPaths,
)
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDoubleSpinBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from addons.output_profiles import (
    shown_name,
    AAC_BITRATES,
    OutputProfile,
    load_profiles,
    save_profiles,
    CRF_AUTO,
    GOP_AUTO,
    GOP_MAX,
    CRF_MAX,
    DEFAULT_PRESET,
    AUDIO_SYNC_MIN,
    AUDIO_SYNC_MAX,
    LEVEL_TARGET_MIN,
    LEVEL_TARGET_MAX,
    LEVEL_TARGET_DEFAULT,
    LEVEL_GAIN_MIN,
    LEVEL_GAIN_MAX,
    RESIZE_MAX,
    RESIZE_MIN,
    RESIZE_PRESETS,
    RESIZE_SOURCE,
)

_CONTAINERS = [
    (QT_TRANSLATE_NOOP("ProfileEditor", "Match Source"), "match"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Matroska MKV"), "mkv"),
    ("MP4", "mp4"),
]
_VIDEO = [
    (QT_TRANSLATE_NOOP("ProfileEditor", "Copy (lossless)"), "copy"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "HEVC (re-encode)"), "hevc"),
]
_AUDIO = [
    (QT_TRANSLATE_NOOP("ProfileEditor", "Smart copy (lossless)"), "copy"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Re-encode to AAC"), "aac"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "No audio (silent)"), "none"),
]
_ASPECT = [
    (QT_TRANSLATE_NOOP("ProfileEditor", "Source"), "source"),
    ("4:3", "4:3"),
    ("16:9", "16:9"),
]
# Encoder speed presets, shown slowest-first so the quality/time trade reads
# top to bottom.  The data values are the x264/x265 preset names.
_PRESETS = [
    (QT_TRANSLATE_NOOP("ProfileEditor", "Slower (best quality)"), "slow"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Slow"), "medium"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Default"), "faster"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Fast"), "superfast"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Fastest (lowest quality)"), "ultrafast"),
]

_CROP = [
    (QT_TRANSLATE_NOOP("ProfileEditor", "None (lossless)"), "none"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Auto-detect bars"), "auto"),
    (QT_TRANSLATE_NOOP("ProfileEditor", "Fixed pixels"), "fixed"),
]


def _combo(pairs):
    c = QComboBox()
    for label, data in pairs:
        # Labels are marked with QT_TRANSLATE_NOOP above; translate them here
        # for display, while the data value stays the English key.
        c.addItem(QCoreApplication.translate("ProfileEditor", label), data)
    return c


def _select_data(combo, data):
    i = combo.findData(data)
    if i >= 0:
        combo.setCurrentIndex(i)


class CropPreviewDialog(QDialog):
    """Shows a real frame from the open recording with the crop shaded in.

    A slider scrubs through the recording so the user can pick a frame to crop
    against; the four edge values shade the cropped-away regions live; and
    'Auto-detect' fills them from the bars on the current frame.  On OK it
    returns the chosen (top, bottom, left, right).
    """

    _BOX_W = 520
    _BOX_H = 320

    def __init__(self, top, bottom, left, right, sample_source="", parent=None,
                 auto_on_open=False):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Crop preview"))
        self._sample = sample_source
        self._src_w = 0
        self._src_h = 0
        self._sar = None           # source pixel aspect ratio, probed once
        self._base = None          # fitted QPixmap of the current frame, no overlay
        self._result = None
        self._tmp_png = None
        self._auto_pending = auto_on_open

        from export import crop as _crop
        self._crop = _crop
        self._duration = _crop.source_duration(sample_source) if sample_source else 0.0

        v = QVBoxLayout(self)

        self._name_label = QLabel(
            os.path.basename(sample_source) if sample_source else "No recording open."
        )
        self._name_label.setStyleSheet("color: gray;")
        v.addWidget(self._name_label)

        self._view = QLabel(self.tr("Loading…"))
        self._view.setAlignment(Qt.AlignCenter)
        self._view.setFixedSize(self._BOX_W, self._BOX_H)
        self._view.setStyleSheet(
            "background:#1b1b1f; border:1px solid #3a3a3a; color:#777;"
        )
        v.addWidget(self._view, 0, Qt.AlignHCenter)

        # Scrub slider to pick a frame.
        srow = QHBoxLayout()
        srow.addWidget(QLabel(self.tr("Frame:")))
        self._slider = QSlider(Qt.Horizontal)
        self._slider.setRange(0, 1000)
        self._slider.setValue(400)                 # ~40% in by default
        self._slider.valueChanged.connect(self._on_scrub)
        srow.addWidget(self._slider, 1)
        v.addLayout(srow)

        # Edge values + auto-detect.
        crow = QHBoxLayout()
        self._spins = {}
        for key in (QT_TRANSLATE_NOOP("ProfileEditor", "Top"),
                    QT_TRANSLATE_NOOP("ProfileEditor", "Bottom"),
                    QT_TRANSLATE_NOOP("ProfileEditor", "Left"),
                    QT_TRANSLATE_NOOP("ProfileEditor", "Right")):
            crow.addWidget(QLabel(QCoreApplication.translate("ProfileEditor", key)))
            sp = QSpinBox()
            sp.setRange(0, 4000)
            sp.setSingleStep(2)
            sp.valueChanged.connect(self._render)
            crow.addWidget(sp)
            self._spins[key.lower()] = sp
        crow.addStretch(1)
        self._auto_btn = QPushButton(self.tr("Auto-detect"))
        self._auto_btn.clicked.connect(self._auto)
        crow.addWidget(self._auto_btn)
        v.addLayout(crow)

        for key, val in (("top", top), ("bottom", bottom),
                         ("left", left), ("right", right)):
            self._spins[key].blockSignals(True)
            self._spins[key].setValue(int(val))
            self._spins[key].blockSignals(False)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        v.addWidget(buttons)

        # Debounce scrubbing so we don't spawn ffmpeg on every pixel of drag.
        self._scrub_timer = QTimer(self)
        self._scrub_timer.setSingleShot(True)
        self._scrub_timer.setInterval(160)
        self._scrub_timer.timeout.connect(self._load_current_frame)

        # Load the first frame once the dialog is up.
        if sample_source:
            QTimer.singleShot(0, self._load_current_frame)
        else:
            self._view.setText(self.tr("No recording open."))

    def _edges(self):
        return (self._spins["top"].value(), self._spins["bottom"].value(),
                self._spins["left"].value(), self._spins["right"].value())

    def _on_scrub(self, _value):
        self._scrub_timer.start()

    def _current_time(self):
        if self._duration > 0:
            return self._duration * (self._slider.value() / 1000.0)
        return 0.0

    def _load_current_frame(self):
        if not self._sample:
            return
        if self._tmp_png is None:
            fd, png = tempfile.mkstemp(suffix=".png", prefix="vrdcrop_")
            os.close(fd)
            self._tmp_png = png
        ok = self._crop.extract_frame(
            self._sample, self._tmp_png, at_seconds=self._current_time()
        )
        full = QPixmap(self._tmp_png) if ok else QPixmap()
        if full.isNull():
            self._view.setText(self.tr("Couldn't read a frame here."))
            self._base = None
            return
        self._src_w, self._src_h = full.width(), full.height()
        # Broadcast SD is anamorphic (stored 720x576, displayed 16:9), and the
        # extracted frame comes out at the stored size - shown as-is it looks
        # squashed.  Resample it to square pixels first so the preview keeps
        # the on-screen shape.  The crop values stay in stored-pixel
        # coordinates: _render's scale factors (fitted size over stored size)
        # map them onto the widened picture correctly.
        if self._sar is None:
            self._sar = self._crop.source_sar(self._sample)
        if abs(self._sar - 1.0) > 0.01:
            display_w = max(2, int(round(self._src_w * self._sar)))
            full = full.scaled(
                display_w, self._src_h,
                Qt.IgnoreAspectRatio, Qt.SmoothTransformation
            )
        # Fit the whole frame inside the fixed box, keeping aspect, so nothing is
        # ever clipped (top/bottom bars included).
        self._base = full.scaled(
            self._BOX_W, self._BOX_H, Qt.KeepAspectRatio, Qt.SmoothTransformation
        )
        self._render()
        # If opened from auto mode, show what auto would crop on this frame.
        if self._auto_pending:
            self._auto_pending = False
            self._auto()

    def _auto(self):
        if not self._sample:
            return
        from PySide6.QtWidgets import QApplication
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            edges = self._crop.detect_crop_window(
                self._sample, self._current_time(), self._src_w, self._src_h
            )
        finally:
            QApplication.restoreOverrideCursor()
        for key, val in zip(("top", "bottom", "left", "right"), edges):
            self._spins[key].blockSignals(True)
            self._spins[key].setValue(val)
            self._spins[key].blockSignals(False)
        self._render()

    def _render(self):
        if self._base is None or not (self._src_w and self._src_h):
            return
        pix = self._base.copy()
        sx = pix.width() / self._src_w
        sy = pix.height() / self._src_h
        top, bottom, left, right = self._edges()
        t, b = int(top * sy), int(bottom * sy)
        l, r = int(left * sx), int(right * sx)
        painter = QPainter(pix)
        shade = QColor(0, 0, 0, 150)
        if t:
            painter.fillRect(0, 0, pix.width(), t, shade)
        if b:
            painter.fillRect(0, pix.height() - b, pix.width(), b, shade)
        if l:
            painter.fillRect(0, 0, l, pix.height(), shade)
        if r:
            painter.fillRect(pix.width() - r, 0, r, pix.height(), shade)
        painter.setPen(QColor(47, 155, 255))
        painter.drawRect(
            l, t, max(0, pix.width() - l - r - 1),
            max(0, pix.height() - t - b - 1)
        )
        painter.end()
        self._view.setPixmap(pix)
        self._view.repaint()       # force an immediate redraw

    def _accept(self):
        self._result = self._edges()
        self.accept()

    def result_box(self):
        return self._result

    def cleanup(self):
        if self._tmp_png and os.path.exists(self._tmp_png):
            try:
                os.remove(self._tmp_png)
            except OSError:
                pass


class ProfileEditDialog(QDialog):
    """Edit a single profile."""

    def __init__(self, profile, parent=None, sample_source=""):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Output Profile"))
        self._result = None
        self._sample_source = sample_source

        layout = QVBoxLayout(self)

        # Two columns of grouped settings - video and picture on the left,
        # audio and saving on the right.  A single column of twenty rows had
        # grown taller than a laptop screen, and stretching every dropdown to
        # the dialog's width made each about twice as wide as its longest
        # entry; here each dropdown is as wide as its contents and no wider.
        name_row = QHBoxLayout()
        name_row.addWidget(QLabel(self.tr("Profile name:")))
        # A built-in profile shows its name in the interface language, and
        # keeps its English name whatever is typed here (since 2.21.1): jobs, the
        # batch default and the config all know it by that name.
        self._builtin_name = profile.name if profile.builtin else None
        self.name_edit = QLineEdit(shown_name(profile))
        self.name_edit.setReadOnly(profile.builtin)
        name_row.addWidget(self.name_edit, 1)
        layout.addLayout(name_row)

        def group(title, grow=False):
            box = QGroupBox(title)
            form = QFormLayout(box)
            # Fields keep their own width unless the group is told to grow
            # them - only the Saving group does, for the folder box.
            form.setFieldGrowthPolicy(
                QFormLayout.AllNonFixedFieldsGrow if grow
                else QFormLayout.FieldsStayAtSizeHint)
            form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            return box, form

        video_box, video_form = group(self.tr("Video"))
        picture_box, picture_form = group(self.tr("Picture"))
        audio_box, audio_form = group(self.tr("Audio"))
        saving_box, saving_form = group(self.tr("Saving"), grow=True)
        columns = QHBoxLayout()
        for boxes in ((video_box, picture_box), (audio_box, saving_box)):
            column = QVBoxLayout()
            for box in boxes:
                column.addWidget(box)
            column.addStretch(1)
            columns.addLayout(column)
        layout.addLayout(columns)

        # The group that row() adds to; set before each run of rows.
        target = [video_form]

        def row(label, widget):
            if isinstance(widget, QComboBox):
                widget.setSizeAdjustPolicy(QComboBox.AdjustToContents)
                widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
            target[0].addRow(label, widget)
            return widget

        def row_layout(label, inner):
            """A row whose field is a layout of several widgets."""
            holder = QWidget()
            inner.setContentsMargins(0, 0, 0, 0)
            holder.setLayout(inner)
            target[0].addRow(label, holder)
            return holder

        target[0] = saving_form
        self.container_combo = row(self.tr("Container:"), _combo(_CONTAINERS))
        _select_data(self.container_combo, profile.container)

        target[0] = video_form

        self.video_combo = row(self.tr("Video:"), _combo(_VIDEO))
        _select_data(self.video_combo, getattr(profile, "video", "copy"))

        self.video_combo.currentIndexChanged.connect(self._on_video_changed)

        # Encoder speed and quality.  These only bite when something is actually
        # re-encoded (HEVC output, or a crop), so they're greyed out otherwise.
        self.preset_combo = row(self.tr("Encoder speed:"), _combo(_PRESETS))
        _select_data(self.preset_combo, getattr(profile, "preset", DEFAULT_PRESET))
        # The explanations below lived in a long note at the foot of the
        # dialog; they are tooltips now, beside the setting they explain.
        self.preset_combo.setToolTip(self.tr(
            "Used only when the video is re-encoded (HEVC, cropping or "
            "resizing). Slower presets give better quality for the same size, "
            "at the cost of time."
        ))

        self.crf_spin = row(self.tr("Quality (CRF):"), QSpinBox())
        self.crf_spin.setRange(CRF_AUTO, CRF_MAX)
        self.crf_spin.setSpecialValueText(self.tr("Automatic"))
        self.crf_spin.setValue(getattr(profile, "crf", CRF_AUTO))
        self.crf_spin.setToolTip(self.tr(
            "Used only when the video is re-encoded. A lower CRF means better "
            "quality and a bigger file; Automatic picks a sensible value for "
            "the codec, which is what Snipwright has always used."
        ))

        self.gop_spin = row(self.tr("Keyframes every:"), QSpinBox())
        self.gop_spin.setRange(GOP_AUTO, GOP_MAX)  # 0 shows as "Automatic"
        self.gop_spin.setSpecialValueText(self.tr("Automatic"))
        self.gop_spin.setSuffix(self.tr(" seconds"))
        self.gop_spin.setValue(getattr(profile, "gop_seconds", GOP_AUTO))
        self.gop_spin.setToolTip(self.tr(
            "How far apart keyframes are placed - VideoReDo called this Max GOP "
            "length. Wider spacing makes a smaller file at the same quality; "
            "closer spacing makes seeking finer and re-cutting the result "
            "quicker. Automatic uses 5 seconds for HEVC and 1 second when "
            "cropping."
        ))

        target[0] = audio_form
        self.audio_combo = row(self.tr("Audio:"), _combo(_AUDIO))
        _select_data(self.audio_combo, profile.audio)
        self.audio_combo.currentIndexChanged.connect(self._on_audio_changed)

        self.bitrate_combo = row(self.tr("AAC bitrate:"), QComboBox())
        self.bitrate_combo.addItem(self.tr("Automatic"), 0)
        for b in AAC_BITRATES:
            self.bitrate_combo.addItem(self.tr("%d kbps") % b, b)
        _select_data(self.bitrate_combo, profile.audio_bitrate)
        self.bitrate_combo.setToolTip(self.tr(
            "The bitrate used whenever the audio is encoded to AAC - either "
            "because Audio is set to AAC, or because surround is being "
            "downmixed.<br><br>Automatic lets ffmpeg choose, which works out "
            "at around 128 kbps. That is thin for a surround track downmixed "
            "from a Blu-ray; 256 kbps or more suits those better."
        ))

        self.downmix_combo = row(self.tr("Surround audio:"), QComboBox())
        self.downmix_combo.addItem(self.tr("Keep as it is"), "keep")
        self.downmix_combo.addItem(self.tr("Downmix to stereo"), "stereo")
        _select_data(self.downmix_combo, getattr(profile, "downmix", "keep"))
        self.downmix_combo.currentIndexChanged.connect(self._on_audio_changed)
        self.downmix_combo.setToolTip(self.tr(
            "A 5.1 broadcast mix played through two speakers often has very "
            "quiet dialogue, because the centre channel carrying it isn't "
            "there. Downmixing to stereo puts the dialogue back into both "
            "speakers.<br><br>Only tracks with more than two channels are "
            "affected, and those are re-encoded; everything else is copied "
            "untouched."
        ))

        self.level_combo = row(self.tr("Loudness:"), QComboBox())
        self.level_combo.addItem(self.tr("Leave alone"), "none")
        self.level_combo.addItem(self.tr("Normalise (EBU R128)"), "normalise")
        self.level_combo.addItem(self.tr("Compress dynamic range"), "dynamic")
        self.level_combo.addItem(self.tr("Change level"), "gain")
        _select_data(self.level_combo, getattr(profile, "level_mode", "none"))
        self.level_combo.setToolTip(self.tr(
            "<b>Normalise</b> brings the whole programme to a set loudness, "
            "the way broadcasters do. -23 LUFS is the broadcast standard; -16 "
            "suits headphones and quiet rooms.<br><br>"
            "<b>Compress dynamic range</b> lifts quiet dialogue without the "
            "loud moments becoming painful - useful for drama mixed very "
            "quietly.<br><br>"
            "<b>Change level</b> applies a plain gain, up or down."
            "<br><br>Any of these re-encodes the audio; leaving it alone keeps "
            "the lossless copy."
        ))
        self.level_combo.currentIndexChanged.connect(self._on_level_changed)

        self.level_spin = row(self.tr("Target:"), QDoubleSpinBox())
        self.level_spin.setDecimals(1)
        self.level_spin.setSingleStep(0.5)
        # One box, two meanings, so each keeps a figure of its own: carrying
        # one over clamped it to the other's range, and Normalise opened at
        # -5 LUFS - far too loud - instead of -23 (2026-12-21).
        self._saved_level = float(getattr(profile, "level_value",
                                          LEVEL_TARGET_DEFAULT))
        self._level_values = {"normalise": LEVEL_TARGET_DEFAULT, "gain": 0.0}
        self._level_mode = None         # whose figure the box is showing
        if self.level_combo.currentData() in self._level_values:
            self._level_values[self.level_combo.currentData()] = \
                self._saved_level
        self._on_level_changed()

        self.sync_spin = row(self.tr("Audio delay:"), QSpinBox())
        self.sync_spin.setRange(AUDIO_SYNC_MIN, AUDIO_SYNC_MAX)
        self.sync_spin.setSingleStep(10)
        self.sync_spin.setSuffix(self.tr(" ms"))
        self.sync_spin.setValue(getattr(profile, "audio_sync_ms", 0))
        self.sync_spin.setToolTip(self.tr(
            "Shifts the sound relative to the picture, for a recording that "
            "arrived out of sync.<br><br>Use a positive value when the sound "
            "is early, negative when it lags. The audio is still copied "
            "losslessly - only its timing changes."
        ))

        target[0] = picture_form
        self.aspect_combo = row(self.tr("Display aspect:"), _combo(_ASPECT))
        _select_data(self.aspect_combo, profile.aspect)
        self.aspect_combo.setToolTip(self.tr(
            "Applied losslessly: 4:3 or 16:9 is stamped into the video's "
            "aspect signalling without re-encoding, so a wrongly-flagged "
            "recording plays at the right shape. Source leaves it untouched."
        ))

        self.crop_combo = row(self.tr("Cropping:"), _combo(_CROP))
        _select_data(self.crop_combo, getattr(profile, "crop_mode", "none"))
        self.crop_combo.setToolTip(self.tr(
            "Removes black bars, but re-encodes the video (slower, not "
            "lossless). Auto-detect finds the bars per file; Fixed pixels "
            "uses the amounts below."
        ))
        self.crop_combo.currentIndexChanged.connect(self._on_crop_changed)

        # Edge amounts for "Fixed pixels"; greyed out unless that mode is chosen.
        # Laid out as Top/Bottom on one line and Left/Right below, so the dialog
        # stays narrow.  The grid lines up with the dropdowns above, and the
        # Preview button sits to the right of the four boxes.
        crop_row = QHBoxLayout()

        self.crop_spins = {}
        cur_crop = getattr(profile, "crop", (0, 0, 0, 0))
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        # (label, value index in the stored (top, bottom, left, right) tuple,
        #  grid row, grid column for the label)
        spec = (
            (QT_TRANSLATE_NOOP("ProfileEditor", "Top"), 0, 0, 0),
            (QT_TRANSLATE_NOOP("ProfileEditor", "Bottom"), 1, 0, 2),
            (QT_TRANSLATE_NOOP("ProfileEditor", "Left"), 2, 1, 0),
            (QT_TRANSLATE_NOOP("ProfileEditor", "Right"), 3, 1, 2),
        )
        for key, vi, grow, gcol in spec:
            grid.addWidget(
                QLabel(QCoreApplication.translate("ProfileEditor", key)),
                grow, gcol)
            sp = QSpinBox()
            sp.setRange(0, 4000)
            sp.setSingleStep(2)
            sp.setMaximumWidth(64)
            sp.setValue(int(cur_crop[vi]) if vi < len(cur_crop) else 0)
            grid.addWidget(sp, grow, gcol + 1)
            self.crop_spins[key.lower()] = sp
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        crop_row.addLayout(grid, 1)

        self.crop_preview_btn = QPushButton(self.tr("Preview…"))
        self.crop_preview_btn.clicked.connect(self._open_crop_preview)
        crop_row.addWidget(self.crop_preview_btn, 0, Qt.AlignVCenter)
        row_layout(self.tr("Crop pixels:"), crop_row)

        # Picture size.  "Same as source" keeps the lossless copy; a size
        # re-encodes and fits the picture inside it (after any crop), keeping
        # its displayed shape.  "Custom" opens the two boxes below.
        self.resize_combo = row(self.tr("Resolution:"), QComboBox())
        self.resize_combo.addItem(self.tr("Same as source"), "source")
        for rw, rh in RESIZE_PRESETS:
            self.resize_combo.addItem("%dx%d" % (rw, rh), "%dx%d" % (rw, rh))
        self.resize_combo.addItem(self.tr("Custom"), "custom")
        self.resize_combo.setToolTip(self.tr(
            "Scales the picture to fit inside this size, up or down, keeping "
            "its shape - a widescreen film asked for 1280x720 comes out "
            "1280x720 or a little shorter, never stretched.<br><br>"
            "Resizing re-encodes the video (slower, not lossless). An "
            "interlaced recording is deinterlaced at the same time, because "
            "scaling would blend its fields together. Enlarging cannot add "
            "detail that was never there."
        ))
        cur_resize = tuple(getattr(profile, "resize", RESIZE_SOURCE))
        if cur_resize == RESIZE_SOURCE:
            _select_data(self.resize_combo, "source")
        elif cur_resize in RESIZE_PRESETS:
            _select_data(self.resize_combo, "%dx%d" % cur_resize)
        else:
            _select_data(self.resize_combo, "custom")
        self.resize_combo.currentIndexChanged.connect(self._on_resize_changed)

        size_row = QHBoxLayout()
        self.resize_w_spin = QSpinBox()
        self.resize_h_spin = QSpinBox()
        for sp, val in ((self.resize_w_spin, cur_resize[0] or 1280),
                        (self.resize_h_spin, cur_resize[1] or 720)):
            sp.setRange(RESIZE_MIN, RESIZE_MAX)
            sp.setSingleStep(2)
            sp.setValue(int(val))
        size_row.addWidget(self.resize_w_spin, 1)
        size_row.addWidget(QLabel("x"))
        size_row.addWidget(self.resize_h_spin, 1)
        row_layout(self.tr("Custom size:"), size_row)

        # Default output directory (read-only field + Choose/Clear).
        dir_row = QHBoxLayout()
        self.dir_edit = QLineEdit(profile.output_dir)
        self.dir_edit.setReadOnly(True)
        # Room for the placeholder, which is longer in German.
        self.dir_edit.setMinimumWidth(
            self.dir_edit.fontMetrics().horizontalAdvance(
                self.tr("(use the export folder)")) + 16)
        if not profile.output_dir:
            self.dir_edit.setPlaceholderText(self.tr("(use the export folder)"))
        dir_row.addWidget(self.dir_edit, 1)
        choose = QPushButton(self.tr("Choose…"))
        choose.clicked.connect(self._choose_dir)
        clear = QPushButton(self.tr("Clear"))
        clear.clicked.connect(lambda: self.dir_edit.setText(""))
        dir_row.addWidget(choose)
        dir_row.addWidget(clear)
        target[0] = saving_form
        row_layout(self.tr("Default directory:"), dir_row)

        # One line; the detail is in each setting's tooltip.
        note = QLabel(self.tr(
            "Anything that re-encodes the video (HEVC, cropping or resizing) "
            "is slower and not lossless. Hover over a setting for details."
        ))
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        layout.addWidget(note)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._keep_builtin = profile.builtin
        self._on_audio_changed()
        self._sync_encoder_rows()
        self._on_crop_changed()
        self._on_resize_changed()

        # Size to what the layout actually needs rather than a fixed size:
        # a hardcoded height once clipped the first and last rows, and the
        # German labels are wider than the English.  The minimum stops it
        # being dragged back down into clipping.
        self.adjustSize()
        hint = self.sizeHint()
        self.resize(hint.width(), hint.height())
        self.setMinimumSize(hint.width(), hint.height())

    def _on_video_changed(self):
        self._sync_encoder_rows()

    def _sync_encoder_rows(self):
        """Encoder speed and CRF matter only when the video is re-encoded, which
        happens for HEVC output, when cropping or when resizing.  A lossless
        copy ignores both, so grey them out rather than imply they do
        something.

        The resize combo is looked up with getattr: the crop combo's handler
        runs this before the resize row has been built."""
        resize = getattr(self, "resize_combo", None)
        reencodes = (
            self.video_combo.currentData() == "hevc"
            or self.crop_combo.currentData() != "none"
            or (resize is not None and resize.currentData() != "source")
        )
        self.preset_combo.setEnabled(reencodes)
        self.crf_spin.setEnabled(reencodes)
        self.gop_spin.setEnabled(reencodes)

    def _on_resize_changed(self):
        self._sync_encoder_rows()
        custom = self.resize_combo.currentData() == "custom"
        self.resize_w_spin.setEnabled(custom)
        self.resize_h_spin.setEnabled(custom)

    def _resize_value(self):
        """The chosen picture size as (width, height), (0, 0) for the source."""
        data = self.resize_combo.currentData()
        if data == "custom":
            return (self.resize_w_spin.value(), self.resize_h_spin.value())
        if data and data != "source":
            w, h = data.split("x")
            return (int(w), int(h))
        return RESIZE_SOURCE

    def _on_crop_changed(self):
        self._sync_encoder_rows()
        mode = self.crop_combo.currentData()
        fixed = mode == "fixed"
        for sp in self.crop_spins.values():
            sp.setEnabled(fixed)
        # Preview is for seeing the crop on a real frame, so it needs a crop
        # mode (not "none") and a recording open to preview against.
        if mode == "none":
            self.crop_preview_btn.setEnabled(False)
            self.crop_preview_btn.setToolTip(
                self.tr("Set cropping to Auto-detect or Fixed to preview.")
            )
        elif not self._sample_source:
            self.crop_preview_btn.setEnabled(False)
            self.crop_preview_btn.setToolTip(
                self.tr("Open a recording first to preview the crop.")
            )
        else:
            self.crop_preview_btn.setEnabled(True)
            self.crop_preview_btn.setToolTip("")

    def _open_crop_preview(self):
        cur = (self.crop_spins["top"].value(), self.crop_spins["bottom"].value(),
               self.crop_spins["left"].value(), self.crop_spins["right"].value())
        dlg = CropPreviewDialog(
            *cur, sample_source=self._sample_source, parent=self,
            auto_on_open=(self.crop_combo.currentData() == "auto"),
        )
        accepted = dlg.exec()
        box = dlg.result_box()
        dlg.cleanup()
        if accepted and box:
            for key, val in zip(("top", "bottom", "left", "right"), box):
                self.crop_spins[key].setValue(int(val))
            # Setting a crop by eye means fixed pixel values.
            _select_data(self.crop_combo, "fixed")
            self._on_crop_changed()

    def _on_level_changed(self):
        """Re-purpose the value box for whichever loudness mode is chosen.

        The same box is a LUFS target for normalisation and a dB change for
        gain, and means nothing for the other two - so its range, suffix and
        label all follow the mode rather than sitting there as a bare number
        the user has to interpret.
        """
        mode = self.level_combo.currentData()
        # Keep what was typed for the mode being left, in case it is chosen
        # again.  Before setRange below, which clamps the number.
        if self._level_mode in self._level_values:
            self._level_values[self._level_mode] = self.level_spin.value()
        self._level_mode = mode
        if mode == "normalise":
            self.level_spin.setEnabled(True)
            self.level_spin.setRange(LEVEL_TARGET_MIN, LEVEL_TARGET_MAX)
            self.level_spin.setSuffix(self.tr(" LUFS"))
            self.level_spin.setValue(self._level_values[mode])
        elif mode == "gain":
            self.level_spin.setEnabled(True)
            self.level_spin.setRange(LEVEL_GAIN_MIN, LEVEL_GAIN_MAX)
            self.level_spin.setSuffix(self.tr(" dB"))
            self.level_spin.setValue(self._level_values[mode])
        else:
            # "none" has nothing to set; "dynamic" has no single figure.  The
            # number stays in view, greyed, as the profile has it.
            self.level_spin.setEnabled(False)
            self.level_spin.setRange(LEVEL_TARGET_MIN, LEVEL_GAIN_MAX)
            self.level_spin.setValue(self._saved_level)
            self.level_spin.setSuffix("")
        # Any loudness processing encodes, so the bitrate applies.
        if hasattr(self, "bitrate_combo"):
            self._on_audio_changed()

    def _on_audio_changed(self):
        """Enable the AAC bitrate when anything will actually encode AAC.

        That is not only "Audio: AAC" - a surround downmix has to re-encode the
        folded tracks whatever the audio mode says, and those land as AAC too.
        Leaving the control greyed in that case meant no bitrate reached ffmpeg
        and its default applied, so a 5.1 DTS-HD track could be folded down to
        a rather thin 130 kbps without the setting that governs it being
        reachable.

        "No audio" overrides all of it: there is no track left to give a
        bitrate, fold down or level, so every audio control below is greyed
        rather than left offering settings that cannot apply.

        Every widget is looked up with getattr rather than touched directly.
        __init__ calls _on_level_changed() partway through construction - to
        set the loudness box's range before its value - and that calls this,
        so half these widgets do not exist yet the first time it runs.  The
        getattr on level_combo below was already here for that reason; the
        rest now follow it.
        """
        silent = self.audio_combo.currentData() == "none"
        for name in ("downmix_combo", "level_combo", "level_spin",
                     "sync_spin"):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setEnabled(not silent)
        if silent:
            bitrate = getattr(self, "bitrate_combo", None)
            if bitrate is not None:
                bitrate.setEnabled(False)
            return

        level = getattr(self, "level_combo", None)
        downmix = getattr(self, "downmix_combo", None)
        encodes_aac = (
            self.audio_combo.currentData() == "aac"
            or (downmix is not None and downmix.currentData() == "stereo")
            # Any loudness processing re-encodes every track, so the bitrate
            # governs the result just as much as it does for a downmix.
            or (level is not None and level.currentData() != "none")
        )
        bitrate = getattr(self, "bitrate_combo", None)
        if bitrate is not None:
            bitrate.setEnabled(encodes_aac)
        # Re-apply what the loudness mode says about its own value box, which
        # the blanket enable above has just overridden.  Done inline rather
        # than by calling _on_level_changed(), which calls back into this
        # method - the two would recurse into each other without end.
        spin = getattr(self, "level_spin", None)
        if level is not None and spin is not None:
            spin.setEnabled(level.currentData() in ("normalise", "gain"))

    def _choose_dir(self):
        start = self.dir_edit.text().strip() or ""
        folder = QFileDialog.getExistingDirectory(
            self, self.tr("Choose default output folder"), start
        )
        if folder:
            self.dir_edit.setText(folder)

    def _accept(self):
        name = self._builtin_name or self.name_edit.text().strip()
        if not name:
            QMessageBox.information(self, self.tr("Output Profile"), self.tr("Please give the profile a name."))
            return
        crf = self.crf_spin.value()
        if crf != CRF_AUTO and (crf < 18 or crf > 30):
            if crf < 18:
                warning = self.tr(
                    "A CRF below 18 gives very large files for little visible "
                    "gain."
                )
            else:
                warning = self.tr(
                    "A CRF above 30 is likely to show visible compression "
                    "artefacts."
                )
            reply = QMessageBox.question(
                self, self.tr("Output Profile"),
                self.tr("%s\n\nUse it anyway?") % warning,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        self._result = OutputProfile(
            name,
            self.container_combo.currentData(),
            audio=self.audio_combo.currentData(),
            audio_bitrate=self.bitrate_combo.currentData(),
            audio_sync_ms=self.sync_spin.value(),
            downmix=self.downmix_combo.currentData(),
            level_mode=self.level_combo.currentData(),
            # Unused, it goes back as it came: OK on an untouched profile
            # must not change it.
            level_value=(self.level_spin.value()
                         if self.level_combo.currentData()
                         in self._level_values else self._saved_level),
            aspect=self.aspect_combo.currentData(),
            video=self.video_combo.currentData(),
            preset=self.preset_combo.currentData(),
            crf=self.crf_spin.value(),
            gop_seconds=self.gop_spin.value(),
            crop_mode=self.crop_combo.currentData(),
            crop=(
                self.crop_spins["top"].value(),
                self.crop_spins["bottom"].value(),
                self.crop_spins["left"].value(),
                self.crop_spins["right"].value(),
            ),
            resize=self._resize_value(),
            output_dir=self.dir_edit.text().strip(),
            builtin=self._keep_builtin,
        )
        self.accept()

    def result(self):
        return self._result


class ProfileManagerDialog(QDialog):
    """Manage the list of output profiles."""

    COL_ENABLED, COL_FAV, COL_NAME, COL_CODEC, COL_CONTAINER, COL_MODE = range(6)

    def __init__(self, config, parent=None, sample_source=""):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Manage Output Profiles"))
        self.setMinimumSize(620, 420)
        self.config = config
        self._sample_source = sample_source
        self.profiles = [p.copy() for p in load_profiles(config)]
        self._filling = False

        layout = QVBoxLayout(self)

        body = QHBoxLayout()
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            [self.tr("On"), self.tr("Fav"), self.tr("Profile"),
             self.tr("Codec"), self.tr("Container"), self.tr("Output Mode")]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(self.COL_NAME, QHeaderView.Stretch)
        for c in (self.COL_ENABLED, self.COL_FAV, self.COL_CODEC,
                  self.COL_CONTAINER, self.COL_MODE):
            header.setSectionResizeMode(c, QHeaderView.ResizeToContents)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.itemDoubleClicked.connect(lambda _i: self._edit())
        body.addWidget(self.table, 1)

        side = QVBoxLayout()
        for label, slot in (
            (self.tr("Add…"), self._add),
            (self.tr("Edit…"), self._edit),
            (self.tr("Duplicate"), self._duplicate),
            (self.tr("Delete"), self._delete),
            (self.tr("Move Up"), lambda: self._move(-1)),
            (self.tr("Move Down"), lambda: self._move(1)),
        ):
            b = QPushButton(label)
            b.clicked.connect(slot)
            side.addWidget(b)
        side.addSpacing(12)
        for label, tip, slot in (
            (self.tr("Export…"),
             self.tr("Save your own profiles to a file, as a backup or to "
                     "take to another computer."), self._export),
            (self.tr("Import…"),
             self.tr("Add the profiles in a file exported from Snipwright to "
                     "this list."), self._import),
        ):
            b = QPushButton(label)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            side.addWidget(b)
        side.addStretch(1)
        body.addLayout(side)
        layout.addLayout(body)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).clicked.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._fill_table()

    # -- table --------------------------------------------------------------
    def _fill_table(self):
        self._filling = True

        def _pl(text):
            """Translate a built-in (English) profile name or label."""
            return QCoreApplication.translate("ProfileEditor", text)

        self.table.setRowCount(len(self.profiles))
        for i, p in enumerate(self.profiles):
            on = QTableWidgetItem()
            on.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            on.setCheckState(Qt.Checked if p.enabled else Qt.Unchecked)
            self.table.setItem(i, self.COL_ENABLED, on)

            fav = QTableWidgetItem("\u2605" if p.favourite else "\u2606")
            fav.setTextAlignment(Qt.AlignCenter)
            self.table.setItem(i, self.COL_FAV, fav)

            # Built-in profiles carry English names ("Match Source"), as do the
            # codec/container/mode labels; translate those for display so the
            # table matches the dropdowns in the editor.  Names the user typed
            # are shown exactly as entered, and the stored name never changes.
            display_name = _pl(p.name) if p.builtin else p.name
            self.table.setItem(i, self.COL_NAME, QTableWidgetItem(display_name))
            self.table.setItem(
                i, self.COL_CODEC, QTableWidgetItem(_pl(p.codec_label)))
            self.table.setItem(
                i, self.COL_CONTAINER, QTableWidgetItem(_pl(p.container_label)))
            self.table.setItem(
                i, self.COL_MODE, QTableWidgetItem(_pl(p.output_mode_label)))
        self._filling = False

    def _on_item_changed(self, item):
        if self._filling or item.column() != self.COL_ENABLED:
            return
        row = item.row()
        if 0 <= row < len(self.profiles):
            self.profiles[row].enabled = item.checkState() == Qt.Checked

    def _on_cell_clicked(self, row, col):
        if col != self.COL_FAV or not (0 <= row < len(self.profiles)):
            return
        p = self.profiles[row]
        p.favourite = not p.favourite
        self._filling = True
        self.table.item(row, self.COL_FAV).setText("\u2605" if p.favourite else "\u2606")
        self._filling = False

    def _selected_row(self):
        idx = self.table.currentRow()
        return idx if 0 <= idx < len(self.profiles) else -1

    # -- actions ------------------------------------------------------------
    def _add(self):
        dlg = ProfileEditDialog(
            OutputProfile(self.tr("New profile"), "match"), self,
            sample_source=self._sample_source,
        )
        if dlg.exec() == QDialog.Accepted:
            self.profiles.append(dlg.result())
            self._fill_table()
            self.table.selectRow(len(self.profiles) - 1)

    def _edit(self):
        row = self._selected_row()
        if row < 0:
            return
        if self.profiles[row].builtin:
            QMessageBox.information(
                self, self.tr("Built-in profile"),
                self.tr(
                    "\u201c%s\u201d is a built-in profile and can't be "
                    "edited here.  Use Duplicate to make your own editable "
                    "copy."
                )
                % shown_name(self.profiles[row]),
            )
            return
        dlg = ProfileEditDialog(
            self.profiles[row], self, sample_source=self._sample_source
        )
        if dlg.exec() == QDialog.Accepted:
            edited = dlg.result()
            edited.favourite = self.profiles[row].favourite
            edited.enabled = self.profiles[row].enabled
            # A rename is remembered, so jobs already queued under the old
            # name - and the batch's default - keep finding this profile.
            old_name = self.profiles[row].name
            if edited.name != old_name:
                self._renames = getattr(self, "_renames", {})
                self._renames[old_name] = edited.name
            self.profiles[row] = edited
            self._fill_table()
            self.table.selectRow(row)

    def _duplicate(self):
        row = self._selected_row()
        if row < 0:
            return
        dup = self.profiles[row].copy()
        dup.name = self.tr("%s copy") % shown_name(dup)
        dup.builtin = False
        self.profiles.insert(row + 1, dup)
        self._fill_table()
        self.table.selectRow(row + 1)

    def _delete(self):
        row = self._selected_row()
        if row < 0:
            return
        p = self.profiles[row]
        if p.builtin:
            QMessageBox.information(
                self, self.tr("Built-in profile"),
                self.tr("\u201c%s\u201d is a built-in profile and can't be "
                        "deleted.") % shown_name(p),
            )
            return
        if QMessageBox.question(
            self, self.tr("Delete Profile"),
            self.tr("Delete the profile \u201c%s\u201d?") % p.name,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        del self.profiles[row]
        self._fill_table()
        if self.profiles:
            self.table.selectRow(min(row, len(self.profiles) - 1))

    def _move(self, delta):
        row = self._selected_row()
        if row < 0:
            return
        new = row + delta
        if not (0 <= new < len(self.profiles)):
            return
        self.profiles[row], self.profiles[new] = self.profiles[new], self.profiles[row]
        self._fill_table()
        self.table.selectRow(new)

    # -- files --------------------------------------------------------------
    @staticmethod
    def _files_dir():
        return (QStandardPaths.writableLocation(
                    QStandardPaths.StandardLocation.DocumentsLocation)
                or os.path.expanduser("~"))

    def _export(self):
        """Write the user's own profiles, as the list now stands, to a file."""
        from addons.profile_files import own_profiles, write_profiles
        title = self.tr("Export Profiles")
        profiles = own_profiles(self.profiles)
        if not profiles:
            QMessageBox.information(
                self, title,
                self.tr("There is nothing to export yet. The built-in "
                        "profiles are not exported, because every copy of "
                        "Snipwright has them."))
            return
        path, _ = QFileDialog.getSaveFileName(
            self, title,
            os.path.join(self._files_dir(), "snipwright-profiles.json"),
            self.tr("Snipwright profiles (*.json);;All files (*)"))
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".json"
            # The file dialog asked about the name as typed, not this one.
            if os.path.exists(path) and QMessageBox.question(
                self, title,
                self.tr("“%s” already exists. Replace it?")
                % os.path.basename(path),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                return
        try:
            write_profiles(path, profiles)
        except OSError as exc:
            QMessageBox.critical(
                self, title,
                self.tr("Could not save the profiles:\n\n%s") % (exc,))
            return
        QMessageBox.information(
            self, title,
            self.tr("Exported to %s:") % path + "\n\n"
            + "\n".join(p.name for p in profiles))

    def _import(self):
        """Add a file's profiles to the list.  Like every other change here,
        they are only kept once Save is pressed."""
        from addons.profile_files import (
            ProfileFileError, add_profiles, read_profiles,
        )
        title = self.tr("Import Profiles")
        path, _ = QFileDialog.getOpenFileName(
            self, title, self._files_dir(),
            self.tr("Snipwright profiles (*.json);;All files (*)"))
        if not path:
            return
        try:
            entries = read_profiles(path)
        except OSError as exc:
            QMessageBox.critical(
                self, title,
                self.tr("Could not read the file:\n\n%s") % (exc,))
            return
        except ProfileFileError:
            QMessageBox.warning(
                self, title,
                self.tr("“%s” is not a Snipwright profiles file.")
                % os.path.basename(path))
            return
        result = add_profiles(self.profiles, entries)
        if result.added:
            self._fill_table()
            self.table.selectRow(len(self.profiles) - 1)
        QMessageBox.information(self, title, self._import_report(result))

    def _import_report(self, result):
        def section(heading, names):
            return heading + "\n" + "\n".join("  " + n for n in names)

        parts = []
        if result.added:
            parts.append(section(
                self.tr("Added - press Save to keep them:"), result.added))
        else:
            parts.append(self.tr("No profiles were added."))
        if result.renamed:
            parts.append(section(
                self.tr("Given a new name, because the list already has a "
                        "different profile with that name:"),
                ["%s → %s" % pair for pair in result.renamed]))
        if result.already_there:
            parts.append(section(
                self.tr("Already in the list:"), result.already_there))
        if result.folder_cleared:
            parts.append(section(
                self.tr("Default directory cleared, because the folder is not "
                        "on this computer:"), result.folder_cleared))
        if result.unusable:
            parts.append(section(
                self.tr("Left out, because Snipwright cannot use their "
                        "settings:"),
                [n or self.tr("(no name)") for n in result.unusable]))
        return "\n\n".join(parts)

    def _save(self):
        from addons.output_profiles import record_profile_renames
        self.config["profiles"] = [p.to_dict() for p in self.profiles]
        record_profile_renames(self.config, getattr(self, "_renames", {}))
        save_profiles(self.config, self.profiles)
        self.accept()
