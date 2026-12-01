from PySide6.QtWidgets import (
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QMenu,
)

from PySide6.QtGui import (
    QFont,
)

from PySide6.QtCore import Qt

from utils.timecode import (
    frame_to_timecode,
)


class SceneList(
    QTableWidget,
):

    def __init__(
            self,
            window,
    ):

        super().__init__()

        self.window = window

        self.setColumnCount(
            3
        )

        self.setHorizontalHeaderLabels(
            [
                self.tr("Scene Start"),
                self.tr("Scene End"),
                self.tr("Duration"),
            ]
        )

        #
        # Compact VRD-style appearance
        #

        font = QFont(
            "Sans",
            8,
        )

        self.setFont(
            font
        )

        self.horizontalHeader().setFont(
            font
        )

        self.verticalHeader().hide()

        self.verticalHeader().setDefaultSectionSize(
            18
        )

        self.horizontalHeader().setStretchLastSection(
            True
        )

        self.horizontalHeader().setSectionResizeMode(
            QHeaderView.Stretch
        )

        self.setSelectionBehavior(
            QTableWidget.SelectRows
        )

        # Allow several scenes to be selected at once (Ctrl/Shift click) so
        # they can be removed in one go.
        self.setSelectionMode(
            QTableWidget.ExtendedSelection
        )

        self.setEditTriggers(
            QTableWidget.NoEditTriggers
        )

        self.setShowGrid(
            True
        )

        self.setHorizontalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff
        )

        self.setVerticalScrollBarPolicy(
            Qt.ScrollBarAsNeeded
        )

        self.setFocusPolicy(
            Qt.StrongFocus
        )

        # The only right-click entry is the optional "Play across join";
        # with that setting off (the default) right-click does nothing new.
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context_menu)

    def _context_menu(self, pos):
        settings = self.window.config.get("settings", {})
        if not settings.get("play_across_join", False):
            return
        row = self.rowAt(pos.y())
        if row < 0:
            return
        menu = QMenu(self)
        action = menu.addAction(self.tr("Play across join"))
        # Greyed out where the row has no join: nothing kept before it (the
        # first scene) or after it (a cut at the very end) - the same rule
        # the Info panel's Splice line uses.
        action.setEnabled(self.window.join_span(row) is not None)
        action.triggered.connect(
            lambda _checked=False, r=row: self.window.play_across_join(r))
        menu.exec(self.viewport().mapToGlobal(pos))

    def _mode(self):
        return getattr(self.window, "_edit_mode", lambda: "scene")()

    def apply_mode(self, mode=None):
        """Set the column headings for the current mode.

        Scene Mode lists the scenes being kept; Cut Mode lists the cuts, which
        is how VideoReDo presents it and what makes the mode obvious at a
        glance.
        """
        if mode is None:
            mode = self._mode()

        if mode == "cut":
            headings = (
                self.tr("Cut Start"),
                self.tr("Cut End"),
                self.tr("Duration"),
            )
        else:
            headings = (
                self.tr("Scene Start"),
                self.tr("Scene End"),
                self.tr("Duration"),
            )

        self.setHorizontalHeaderLabels(list(headings))

    def displayed_ranges(self):
        """The ranges this list is showing: the cuts in Cut Mode, the kept
        scenes otherwise.  The kept ranges remain the single source of truth -
        the cuts are derived on demand - so the two can never drift apart."""
        if self._mode() == "cut" and self.window.frames:
            return self.window.selection.cut_ranges(
                len(self.window.frames) - 1)

        return list(self.window.selection.ranges)

    def refresh(
            self,
    ):

        self.apply_mode()

        ranges = self.displayed_ranges()

        self.setRowCount(
            len(
                ranges
            )
        )

        for row, (
                start,
                end,
        ) in enumerate(
            ranges
        ):
            duration = (
                    end
                    -
                    start
                    +
                    1
            )

            start_item = QTableWidgetItem(
                frame_to_timecode(
                    start,
                )
            )
            start_item.setTextAlignment(Qt.AlignCenter)
            self.setItem(
                row,
                0,
                start_item,
            )

            end_item = QTableWidgetItem(
                frame_to_timecode(
                    end,
                )
            )
            end_item.setTextAlignment(Qt.AlignCenter)
            self.setItem(
                row,
                1,
                end_item,
            )

            duration_item = QTableWidgetItem(
                frame_to_timecode(
                    duration,
                )
            )
            duration_item.setTextAlignment(Qt.AlignCenter)
            self.setItem(
                row,
                2,
                duration_item,
            )

        # The scene list is the single funnel every cut edit passes through, so
        # this is the natural place to keep the title's unsaved-changes marker
        # up to date.
        if hasattr(self.window, "_update_title"):
            self.window._update_title()

    def wheelEvent(
            self,
            event,
    ):

        #
        # Scroll the list, and stop there.
        #
        # Qt hands a wheel event to the parent when a scroll area has run out
        # of room, which for this list means the main window picks it up and
        # scrubs the video.  The effect was that scrolling up through the
        # scenes worked normally until the list hit the top, at which point the
        # preview started jumping about instead.  A short list, with nothing to
        # scroll at all, scrubbed from the very first notch.
        #
        # Accepting unconditionally keeps the wheel's job over this list purely
        # local: it scrolls while there's somewhere to go and does nothing
        # otherwise, which is what every other list in the application does.
        #

        super().wheelEvent(
            event
        )

        event.accept()

    def keyPressEvent(
            self,
            event,
    ):

        key = event.key()

        #
        # Transport keys belong to MainWindow
        #

        if key in (
                Qt.Key_Left,
                Qt.Key_Right,
                Qt.Key_Space,
                Qt.Key_Home,
                Qt.Key_End,
        ):
            event.ignore()

            return

        #
        # Ctrl+A is the global "run Comskip" shortcut, so intercept it here too
        # rather than let the table use it to select every row.
        #

        if self.window.keys.match(event, "detect_commercials"):
            self.window.detect_commercials()
            return

        #
        # Enter = jump to scene
        #

        if key in (
                Qt.Key_Return,
                Qt.Key_Enter,
        ):

            row = self.currentRow()

            if row >= 0:
                self.window.scene_double_clicked(
                    row,
                    0,
                )

            return

        #
        # Delete = remove the selected scene(s)
        #

        if key == Qt.Key_Delete:

            self.window.delete_selected_scenes()

            return

        #
        # Any other key the main window has a shortcut for is the main
        # window's: A, F5/F6, S/E, F3/F4 and the rest.  The table used to take
        # them first - a letter went to its type-to-find, so A never toggled a
        # marker while the list had focus (which it does after a row is
        # clicked).
        #

        if self._window_shortcut(event):
            event.ignore()

            return

        #
        # Default table behaviour
        #

        before = self.currentRow()

        super().keyPressEvent(
            event
        )

        #
        # Update info panel after Up/Down - only when the row really moved.
        # This used to run after EVERY key, so F6 pressed with the list
        # focused first sent the playhead back to the start of the selected
        # row and only then went on to the next marker: the same marker every
        # time, stuck in the first scene.  Found while redoing screenshots.
        #

        row = self.currentRow()

        if row >= 0 and row != before:
            # The same path a click takes, so Up/Down also moves the playhead
            # and loads the row into the IN/OUT markers.
            self.window.select_scene_row(row)

    def _window_shortcut(
            self,
            event,
    ):
        """True if `event` is one of the main window's shortcuts, other
        than the keys this list moves through its rows with."""

        if event.key() in (
                Qt.Key_Up,
                Qt.Key_Down,
                Qt.Key_PageUp,
                Qt.Key_PageDown,
                Qt.Key_Tab,
                Qt.Key_Backtab,
        ):
            return False

        keys = self.window.keys

        return any(
            keys.match(event, action)
            for action in keys.shortcuts
        )