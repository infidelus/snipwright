# Start-up timing (item 1r).  Taken before anything else is imported, because
# loading the libraries - Qt above all - is the part of start-up the log could
# not see: its first line is written after they have all loaded.  On Windows
# that part has been slow enough to want an installer change, and this is what
# measures whether any change helps.
import time as _startup_clock
_STARTUP_T0 = _startup_clock.perf_counter()

import os
import sys

# Windows pops (and focuses) a console window for every helper process we run -
# ffmpeg, ffprobe, mkvmerge, Comskip - which makes it impossible to work in
# another application while an export is going.  Patch that away before
# anything can be launched.  No effect on Linux or macOS.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from utils.nowindow import install as _install_nowindow
_install_nowindow()
# A starting folder that has gone makes every mkvmerge run abort - see
# utils/startdir.py.  Before anything starts a helper.
from utils.startdir import ensure_reachable as _ensure_start_dir
_ensure_start_dir()
# Before anything imports numpy - see utils/blas_threads.py.
from utils.blas_threads import use_one_thread as _use_one_blas_thread
_use_one_blas_thread()
import time
import bisect
import logging

import av

from utils.field_answers import record_user_answer

from PySide6.QtCore import (
    Qt,
    QCoreApplication,
    QEvent,
    QObject,
    QThread,
    QTimer,
)
from media.renderer import (
    render_frame,
)
from media.scrub_worker import (
    ScrubWorker,
    frame_label,
)
from media.playback_worker import (
    PlaybackWorker,
)
from media.thumbnail_worker import (
    ThumbnailWorker,
)
from PySide6.QtGui import (
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QProxyStyle,
    QPushButton,
    QSizePolicy,
    QStyle,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
)
from media.frame_index import (
    get_or_build_index,
)
from version import (
    VERSION_STRING,
    APP_NAME,
    VERSION,
)
from media.fetcher import (
    FrameFetcher,
)
from media.frame_sequence import (
    FrameSequence,
)
from media.audio import (
    AudioController,
)
from export.exporter import (
    ExportWorker,
)
from project.selection import (
    SelectionManager,
)
from utils.applog import (
    log_verbose,
)

from utils.timecode import (
    frame_to_timecode,
)
from utils.tool_paths import (
    apply_tool_paths,
    tool_issues,
)
from ui.thumbnail_bar import ThumbnailBar
from project.scenes import (
    SceneManager,
)
from ui.scene_bar import SceneBar
from config.loader import (
    ensure_config,
    save_config,
)
from config.shortcuts import (
    ShortcutManager,
)
from ui.scene_list import (
    SceneList,
)
from ui.info_panel import (
    InfoPanel,
)
from ui.main_joiner import JoinerActions
from ui.main_qsf import QuickStreamFixActions
from ui.main_project import ProjectActions
from ui.main_chalkline import ChalklineActions
from ui.main_menus import MenuActions
from ui.transport_panel import (
    TransportPanel,
    TransportControls,
    ActionBar,
)


# Startup fallback frame rate, used only until a file is opened.  Once a video
# loads, ``self.fps`` is replaced by the file's real, detected rate (see
# ``set_index``), and everything frame-related works from that - so the app
# copes with any frame rate without the user setting anything.
DEFAULT_FPS = 25

# The "open a video" filter, shared with the project commands
# (ui/main_project.py), so it lives in utils/filters.py - built when a dialog
# opens, so that it is in the interface language.
from utils.filters import video_open_filter


log = logging.getLogger("snipwright")


class MainWindow(JoinerActions, QuickStreamFixActions, ProjectActions,
                 ChalklineActions, MenuActions, QMainWindow):

    def __init__(self):

        super().__init__()

        self.config = (
            ensure_config()
        )

        # Prepend any user-configured ffmpeg/ffprobe build to PATH, so every
        # export/join/probe call (which invokes them by bare name) uses it.
        apply_tool_paths(self.config)

        # Prune stale on-disk caches (frame indices + QSF registry) once at
        # startup, by age.  Best-effort and quick; never blocks launch.
        try:
            max_age = self.config.get("settings", {}).get(
                "cache_max_age_days", 30
            )
            from media.frame_index import prune_index_cache
            from repair.qsf_registry import prune as prune_qsf_registry
            prune_index_cache(max_age)
            prune_qsf_registry(max_age)

            # smartcut keeps its own index of each source file, cached beside
            # ours; age it out on the same setting rather than letting it grow
            # without limit.
            from smartcut.index_cache import prune as prune_smartcut_index
            gone = prune_smartcut_index(max_age)
            if gone:
                log.info("Removed %d cached source index/indices.", gone)

            from ui.waveform_strip import prune_waveform_cache
            prune_waveform_cache(max_age)

        except Exception:
            pass

        # Purge old renamer matches too (its own age setting, default 0 = keep).
        try:
            from addons.match_cache import purge_old
            purge_old(
                self.config,
                self.config.get("settings", {}).get(
                    "renamer_cache_max_age_days", 0),
            )
        except Exception:
            pass

        self.keys = (
            ShortcutManager(
                self.config
            )
        )

        self.setWindowTitle(
            VERSION_STRING
        )

        # Snapshot of the scene list as last saved (see the dirty-tracking
        # helpers); empty until a file is loaded.
        self._saved_ranges = []

        # Restore the last-used window size (saved on close).
        win = self.config.get("window", {})
        self.resize(
            int(win.get("width", 1400)),
            int(win.get("height", 900)),
        )
        # If the last session was maximised, restore that once the window is
        # up (deferred so it applies after show()).
        if win.get("maximized", False):
            QTimer.singleShot(0, self.showMaximized)

        # If settings were brought across from the application's previous name,
        # say so rather than moving somebody's configuration about silently.
        QTimer.singleShot(0, self._report_config_migration)

        # Scheduled update check, well after the window is up: it is a
        # background courtesy, not part of starting the editor.  Does nothing
        # unless the user has turned it on and the interval has elapsed.
        QTimer.singleShot(4000, lambda: self.check_for_updates(manual=False))

        self.frames = []
        self.current_frame = 0
        self.selected_scene = None
        self.transport_direction = 0

        #
        # On-demand decoding (replaces the in-RAM frame list)
        #

        self.index = None
        self.fetcher = None
        self.index_builder = None
        self.source_size_mb = 0.0
        self.source_size_bytes = 0

        #
        # Background decoder for responsive timeline scrubbing.
        #

        self.scrub_worker = None
        self.scrub_thread = None
        self.playback_worker = None
        self.playback_thread = None
        self.thumb_worker = None
        self.thumb_thread = None

        self.transport_timer = QTimer()
        # Precise: during playback it ticks several times a frame (see
        # _playback_interval), and a coarse timer may fire up to 5% late.
        self.transport_timer.setTimerType(Qt.PreciseTimer)
        self.transport_started = False
        self.playing = False

        # Part-notches of mouse wheel not yet acted on, so trackpads and
        # high-resolution wheels scrub smoothly rather than in leaps.
        self._wheel_accum = 0

        self.fps = DEFAULT_FPS

        #
        # Playback audio (Qt Multimedia when available; a silent no-op if the
        # multimedia module isn't installed).  Created before the transport
        # widgets, since the volume control reads it.
        #
        self._audio_active = False
        self.audio = AudioController(
            volume=(
                self.config
                .get("settings", {})
                .get("volume", 80)
            ) / 100.0,
            latency_ms=(
                self.config
                .get("settings", {})
                .get("audio_latency_ms", 0)
            ),
        )

        # Batch queue + worker live here (not on the dialog), so a batch keeps
        # running when the Batch Manager window is closed.
        from batch.controller import BatchController
        self.batch_controller = BatchController(self.config, self)
        # A desktop notification when all batch work has ended - the queue
        # and any export handed over with Send to Batch (see all_finished).
        # On the controller rather than in the Batch Manager, so it still
        # arrives when that window was closed while the batch ran.
        self.batch_controller.all_finished.connect(
            self._notify_batch_finished)

        # Quick Stream Fix working copies are whole video files in the system
        # temp folder, and nothing else removes them on Windows.  Age is the
        # only safe test: a copy might belong to a second running Snipwright, or
        # to work the user means to come back to.  Run here, after the batch
        # controller exists, because a queued job's project file can reference
        # a working copy - deleting one would break the job.
        try:
            self._prune_working_copies()
        except Exception:
            log.debug("Working-copy sweep failed", exc_info=True)
        self._batch_dialog = None

        # Working copies a save has been made from, waiting until nothing
        # needs them any more (Settings > Maintenance > Working copies: Delete
        # after a successful save).  Normalised paths.  Filled by the editor's
        # own saves and by finished batch jobs; emptied by _tidy_saved_copies().
        self._qsf_saved = set()
        self.batch_controller.job_done.connect(self._on_batch_job_done)
        # The startup sweep alone never ran for someone who leaves Snipwright
        # open for days (GitHub #21), so it runs every hour as well.
        self._tidy_timer = QTimer(self)
        self._tidy_timer.setInterval(60 * 60 * 1000)
        self._tidy_timer.timeout.connect(self._hourly_tidy)
        self._tidy_timer.start()

        # Fixed trim (seconds) added to where the AUDIO is seeked to, to line
        # the sound up with the picture.  If the sound runs AHEAD of the
        # picture, make this negative (pulls the sound earlier); if it lags,
        # positive.  From audio_latency_ms in the config.
        # From Settings > Sound (audio_latency_ms), along with whether to
        # allow for the sound device's own delay.
        self._audio_offset = 0.0
        self._apply_sound_settings()
        #
        # Playback timing anchors (wall-clock compensated, set on play start).
        #

        self._play_anchor_time = None
        self._play_anchor_frame = 0
        # Whether the anchor follows the sound server's position (see the
        # playback tick).
        self._anchor_follows_sound = False

        # True while the user is dragging the timeline, so playback yields the
        # playhead to the drag instead of fighting it.
        self._scrubbing = False

        self.transport_timer.setTimerType(
            Qt.PreciseTimer
        )

        self.transport_timer.timeout.connect(
            self.transport_step
        )

        self.transport_timer.setInterval(
            round(
                1000 / DEFAULT_FPS
            )
        )

        self.container = None

        # Continuation to run after a programmatic file load completes (used by
        # the QSF-and-reload flow).  None when not awaiting one.
        self._pending_after_load = None

        # Path of the project (.vprj) currently open, set when a project is
        # imported or saved-as.  "Save Project" (Ctrl+P) overwrites this file
        # without prompting; None means there isn't one yet, so it falls back
        # to "Save Project As".
        self.current_project_path = None

        # Background logo learning, when a save has started one.  None when
        # nothing is running; see _maybe_learn_logo().
        self._learn_worker = None

        # The (recording, vprj) pair being learned right now, and the ones
        # waiting.  Learning decodes a whole recording, so only one runs at a
        # time - but a save made while one is running is QUEUED rather than
        # dropped, which is what used to happen.  The pair is what identifies
        # a job: re-saving the same project should not queue it twice, while
        # a different recording must not be mistaken for it.
        self._learn_current = None
        self._learn_queue = []

        # Channel name of the pass in progress, for the status-bar indicator.
        self._learn_channel = None

        # The joiner list (segments to be joined into one video).  Persists for
        # the lifetime of the window; edited via the Joiner menu.
        from project.joiner import JoinerList
        self.joiner_list = JoinerList()

        # Path of the original recording the user opened.  Survives a Quick
        # Stream Fix swapping in a /tmp working copy, so output names track the
        # real recording rather than the temp.
        self.original_source = None

        # Path of the file currently loaded (may be a /tmp QSF working copy).
        # Initialised here so helpers that read it (e.g. when naming a QSF temp
        # during the very first open) never hit an unset attribute.
        self.current_filename = None

        # After a QSF reload, remembers the (out_path, out_format,
        # profile_name) the user had chosen, so the next Save can default to
        # the same destination and the exact same profile.
        self._pending_export = None
        # The profile name chosen for an export in flight, captured so the
        # QSF-and-reload path can carry it into _pending_export.
        self._pending_profile_name = None

        self.selection = (
            SelectionManager()
        )

        self.scenes = (
            SceneManager()
        )

        self.build_ui()
        self.build_menu()

    def build_ui(self):

        root = QWidget()

        self.setCentralWidget(
            root
        )
        # Accept video files dropped onto the window (see dragEnterEvent /
        # dropEvent below): one file opens in the editor, several go to the
        # joiner, mirroring Open Video.
        self.setAcceptDrops(True)

        layout = QVBoxLayout(
            root
        )

        self.preview = QLabel()

        self.preview.setStyleSheet("""
            background:black;
        """)

        #
        # The preview holds a pixmap; without this its size hint grows with
        # the image and can fight the window manager (stuck size, lost
        # maximise toggle).  Ignored = the label never dictates window size.
        #

        self.preview.setMinimumSize(
            1,
            1,
        )

        self.preview.setSizePolicy(
            QSizePolicy.Ignored,
            QSizePolicy.Ignored,
        )

        self.preview.setAlignment(
            Qt.AlignCenter
        )

        #
        # Click the preview to toggle play/pause.
        #

        self.preview.mousePressEvent = (
            self._preview_clicked
        )

        # Picture-type (I/P/B) overlay drawn on top of the preview pixmap. The
        # letter is refreshed as frames arrive; whether it's drawn depends on
        # the frame-type display setting (set via _apply_frame_type_display).
        self.preview._ft_letter = ""
        self._show_preview_frame_type = False
        self._preview_default_paint = self.preview.paintEvent
        self.preview.paintEvent = self._preview_paint_event

        #
        # Main content area
        #

        content = QHBoxLayout()

        #
        # Left side
        #

        left = QVBoxLayout()

        left.setSpacing(
            8
        )

        left.setContentsMargins(
            0,
            0,
            0,
            0,
        )

        left.addWidget(
            self.preview,
            stretch=1,
        )

        self.thumbnail_bar = ThumbnailBar(
            self
        )

        left.addWidget(
            self.thumbnail_bar
        )

        # Apply the saved frame-type display setting now both the bar and the
        # preview exist.
        self._apply_frame_type_display()

        self.scene_bar = SceneBar(
            self
        )

        left.addWidget(
            self.scene_bar
        )

        self.transport_panel = (
            TransportPanel(
                self
            )
        )

        left.addWidget(
            self.transport_panel
        )

        self.transport_controls = (
            TransportControls(
                self
            )
        )

        left.addWidget(
            self.transport_controls
        )

        self.action_bar = (
            ActionBar(
                self
            )
        )

        left.addWidget(
            self.action_bar
        )

        #
        # Nothing is loaded yet, so the playback / mark / action controls
        # below the timeline start disabled; they're enabled once a video
        # finishes loading and disabled again when the video is closed.
        #
        self._set_controls_enabled(False)

        content.addLayout(
            left,
            8,
        )

        #
        # Right panel
        #

        self.scene_list = SceneList(
            self
        )

        self.scene_list.cellClicked.connect(
            self.scene_clicked
        )

        self.scene_list.cellDoubleClicked.connect(
            self.scene_double_clicked
        )

        self.scene_list.setFixedWidth(
            280
        )

        #
        # remove scrollbars
        #

        self.scene_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarAlwaysOff
        )

        self.scene_list.setVerticalScrollBarPolicy(
            Qt.ScrollBarAsNeeded
        )

        right = QVBoxLayout()

        # Where the Reference Frame panel docks (Edit -> Set Reference
        # Frame): the top of this column, so the scene list gets shorter
        # while it is open and the preview loses nothing.
        self._reference_slot = QVBoxLayout()
        self._reference_slot.setContentsMargins(0, 0, 0, 0)
        right.addLayout(self._reference_slot)

        right.addWidget(
            self.scene_list,
            stretch=1,
        )

        # Invert, above Remove as VideoReDo places its Invert All Cuts.
        self.invert_btn = QPushButton(self.tr("Invert All Scenes"))
        self.invert_btn.setFocusPolicy(Qt.NoFocus)
        self.invert_btn.clicked.connect(self.invert_selection)

        # Remove the highlighted scene(s).  Enabled only while something is
        # selected (see _update_remove_button).
        self.remove_scenes_btn = QPushButton(
            self.tr("Remove Selected Scenes")
        )
        self.remove_scenes_btn.setEnabled(False)
        self.remove_scenes_btn.setFocusPolicy(Qt.NoFocus)
        self.remove_scenes_btn.clicked.connect(
            self.delete_selected_scenes
        )
        self.scene_list.itemSelectionChanged.connect(
            self._update_remove_button
        )

        # All the mode-sensitive widgets now exist, so point them at the
        # current mode - otherwise the interface would show Scene Mode's
        # labels until the first video was opened.
        self._apply_edit_mode()

        right.addWidget(self.invert_btn)

        right.addWidget(
            self.remove_scenes_btn
        )

        self.info_panel = InfoPanel(
            self
        )

        right.addWidget(
            self.info_panel
        )

        content.addLayout(
            right
        )

        # The Charms bar (ui/charms.py): a toolbar on the window's right
        # edge, off by default.  A hidden toolbar takes no space, so with it
        # off the window is exactly as it was before the bar existed.
        from ui.charms import CharmsBar
        self.charms_bar = CharmsBar(self)
        self.addToolBar(Qt.RightToolBarArea, self.charms_bar)
        self._apply_charms()
        self._apply_thumbnails()

        # Keep the scene list's height tied to the video preview's, so its
        # bottom edge lines up with the bottom of the preview rather than
        # running on down past it.  Both columns are the same total height, so
        # matching the list to the preview is all that's needed.
        #
        # Use a MAXIMUM (not a fixed) height: a fixed height is also a hard
        # minimum, which stopped the window shrinking back when un-maximised.
        # A maximum caps the list to the preview while still letting it - and
        # the window - get smaller freely.
        self._preview_default_resize = self.preview.resizeEvent

        def _sync_scene_list_height(event):
            self._preview_default_resize(event)
            self._fit_scene_list()
            # While playing, the background worker pre-scales each frame to a
            # fixed size, so a resize/maximise wouldn't otherwise take effect
            # until the next pause re-rendered.  Two steps keep it smooth:
            #   * immediately rescale the frame already on screen to the new
            #     size, so no old-size picture is left sitting in the resized
            #     window; then
            #   * tell the worker the new size - it flushes its old-size
            #     look-ahead and refills at the new size (see set_size).
            if self.playing and self.playback_worker is not None:
                pm = self.preview.pixmap()
                if pm is not None and not pm.isNull():
                    self.preview.setPixmap(pm.scaled(
                        self.preview.width(),
                        self.preview.height(),
                        Qt.KeepAspectRatio,
                        Qt.SmoothTransformation,
                    ))
                self.playback_worker.set_size(
                    self.preview.width(),
                    self.preview.height(),
                )

        self.preview.resizeEvent = _sync_scene_list_height

        layout.addLayout(
            content
        )

        #
        # Indexing progress bar (lives in the status bar, hidden until used)
        #

        self.index_progress = QProgressBar()

        self.index_progress.setMaximumWidth(
            220
        )

        self.index_progress.setMaximumHeight(
            14
        )

        self.index_progress.setTextVisible(
            True
        )

        self.index_progress.hide()

        self.statusBar().addPermanentWidget(
            self.index_progress
        )

        #
        # Logo-learning indicator (status bar, hidden until learning runs)
        #
        # showMessage() was the wrong vehicle for this.  It timed out after
        # fifteen seconds while the decode ran for minutes, so the user was
        # left with an empty status bar and no sign anything was happening -
        # and anything else calling showMessage() wiped the notice early.  A
        # permanent widget cannot be overwritten and stays until the work is
        # actually done.
        #
        # A label rather than a spinner: an indeterminate QProgressBar
        # animates continuously, which draws the eye for the whole of a
        # multi-minute background task the user did not ask for.  The text
        # says what is happening and how many are waiting, which is the part
        # that matters.

        self.learn_status = QLabel()

        self.learn_status.hide()

        self.statusBar().addPermanentWidget(
            self.learn_status
        )

    def _apply_jump_settings(self):
        """Update the skip buttons' hints after the distances change."""
        controls = getattr(self, "transport_controls", None)
        refresh = getattr(controls, "refresh_jump_tooltips", None)
        if callable(refresh):
            refresh()

    def _apply_tooltip_setting(self):
        """Honour the "Show tooltips" setting straight away.

        The filter covers the editor window only - see _TooltipGate.
        Installing and removing it here means toggling the setting takes
        effect at once, rather than only after a restart.
        """
        app = QApplication.instance()
        if app is None:
            return

        wanted = self.config.get("settings", {}).get("show_tooltips", True)
        gate = getattr(self, "_tooltip_gate", None)

        if wanted:
            if gate is not None:
                app.removeEventFilter(gate)
                self._tooltip_gate = None
        else:
            if gate is None:
                self._tooltip_gate = _TooltipGate(self)
                app.installEventFilter(self._tooltip_gate)

    def _apply_edit_mode_now(self):
        """Switch the interface to the current mode straight away.

        The mode's *starting state* - whether a video opens fully selected or
        empty - can only apply when a video is opened, since it decides how an
        edit begins.  But there's no reason the labels, the list's columns and
        the highlight should wait for that, so changing the setting reshapes
        the interface at once and any edit in progress carries over untouched
        (both modes describe the same cut list, just from opposite ends).
        """
        self._apply_edit_mode()

        if getattr(self, "scene_list", None) is not None:
            self.scene_list.refresh()

        if getattr(self, "scene_bar", None) is not None:
            self.scene_bar.update()

        if getattr(self, "info_panel", None) is not None:
            self.info_panel.update_info()

    def _apply_edit_mode(self):
        """Point the mode-sensitive parts of the UI at the current mode.

        The on-screen buttons and the scene list's column headings change
        between Scene and Cut Mode; the menus offer both sets regardless, so
        either way of working stays available.
        """
        mode = self._edit_mode()

        bar = getattr(self, "action_bar", None)
        if bar is not None:
            bar.apply_mode(mode)

        scene_list = getattr(self, "scene_list", None)
        if scene_list is not None:
            scene_list.apply_mode(mode)

        # The removal button acts on whatever the list is showing, so its
        # label follows too: cuts in Cut Mode, scenes in Scene Mode.
        invert_btn = getattr(self, "invert_btn", None)
        if invert_btn is not None:
            invert_btn.setText(
                self.tr("Invert All Cuts") if mode == "cut"
                else self.tr("Invert All Scenes")
            )
        remove_btn = getattr(self, "remove_scenes_btn", None)
        if remove_btn is not None:
            remove_btn.setText(
                self.tr("Remove Selected Cuts") if mode == "cut"
                else self.tr("Remove Selected Scenes")
            )

    def jump_seconds(self, size):
        """The configured skip distance in seconds for "small", "medium" or
        "large".  Read fresh each time so a change in Settings applies at once.
        """
        defaults = {"small": 10, "medium": 30, "large": 120}
        key = "jump_%s_seconds" % size
        try:
            value = int(
                self.config.get("settings", {}).get(key, defaults[size])
            )
        except (TypeError, ValueError):
            value = defaults[size]
        # A zero or negative skip would do nothing (or run backwards), so fall
        # back rather than leave a dead button.
        return value if value > 0 else defaults[size]

    @staticmethod
    def format_jump_label(seconds):
        """"30 seconds", "2 minutes", "1 min 30 sec" - for tooltips, in the
        interface language (whole phrases for one and for several, not a
        pasted-on "s", which stayed English in German)."""
        seconds = int(seconds)
        if seconds < 60:
            if seconds == 1:
                return QCoreApplication.translate(
                    "MainWindow", "%d second") % seconds
            return QCoreApplication.translate(
                "MainWindow", "%d seconds") % seconds
        mins, secs = divmod(seconds, 60)
        if secs == 0:
            if mins == 1:
                return QCoreApplication.translate(
                    "MainWindow", "%d minute") % mins
            return QCoreApplication.translate(
                "MainWindow", "%d minutes") % mins
        return QCoreApplication.translate(
            "MainWindow", "%(mins)d min %(secs)d sec") % {
                "mins": mins, "secs": secs}

    def _edit_mode(self):
        """The current editing mode: "cut" or "scene".

        Read fresh each time rather than cached, so changing the setting takes
        effect on the next video opened - which is how VideoReDo behaves and
        what the setting's description promises.  Anything unrecognised falls
        back to Cut Mode, the default.
        """
        mode = self.config.get("settings", {}).get("edit_mode", "cut")
        return "scene" if str(mode).lower() == "scene" else "cut"

    def check_for_updates(self, manual=False):
        """Ask GitHub whether a newer release exists.

        Runs on a worker thread: a slow or unreachable network must never hold
        up the editor, and this is a convenience rather than something worth
        waiting for.  `manual` distinguishes the menu item - which should always
        say something, even "you are up to date" - from the scheduled check,
        which stays silent unless there is news.
        """
        from PySide6.QtCore import QThread, Signal, QObject
        from utils import updates as U

        # One check at a time: a second click while the first is in flight
        # would leave two threads racing to put a dialog on screen.
        #
        # The finished thread deletes its C++ object (finished -> deleteLater)
        # while this attribute keeps the Python wrapper, so a second check can
        # arrive holding a reference to something already destroyed and
        # isRunning() raises RuntimeError from shiboken rather than answering.
        # That crashed the scheduled check for anyone who used the menu item
        # in the first four seconds after launch.
        #
        # A thread whose object has gone is not running, by definition, so the
        # answer is simply "no" - and the stale reference is dropped so the
        # next call does not have to work it out again.
        existing = getattr(self, "_update_thread", None)
        if existing is not None:
            try:
                if existing.isRunning():
                    return
            except RuntimeError:
                pass
            self._update_thread = None

        settings = self.config.setdefault("settings", {})
        if not manual:
            interval = settings.get("update_check", U.DEFAULT_INTERVAL)
            if not U.due(settings.get("last_update_check", 0), interval):
                return

        # Record the attempt now, not on success: a machine that is offline
        # every morning should not retry on every launch.
        settings["last_update_check"] = time.time()
        save_config(self.config)

        class _Worker(QObject):
            done = Signal(object, object)

            def run(self):
                tag, page = U.fetch_latest()
                self.done.emit(tag, page)

        thread = QThread(self)
        worker = _Worker()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        # Connect to a BOUND METHOD of this window, never a lambda.  A lambda
        # has no QObject receiver, so Qt cannot work out which thread should
        # run it and executes it directly on the emitting thread - here, the
        # worker.  The handler puts a QMessageBox on screen, and building a
        # widget off the GUI thread deadlocks Windows outright (an empty dialog
        # and a frozen main window).  A bound method of a main-thread QObject
        # gives Qt the receiver it needs, and the call is queued properly.
        worker.done.connect(self._on_update_result)
        worker.done.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        # Drop our reference as it goes, so the common path never leaves a
        # wrapper pointing at a deleted object.  The guard above is still
        # needed for the orderings where deletion beats this.
        thread.finished.connect(lambda: setattr(self, "_update_thread", None))
        # `manual` can't ride along on the signal, so park it for the handler.
        self._update_manual = manual
        # Keep references, or Python collects the thread mid-flight.
        self._update_thread = thread
        self._update_worker = worker
        thread.start()

    def _on_update_result(self, tag, page):
        """Report the result.  Runs on the GUI thread - see the connect() above.

        `manual` comes from the attribute rather than the signal: a Qt signal
        carries only its declared arguments, and adding a lambda to smuggle one
        more in is exactly what broke this.
        """
        from utils import updates as U

        manual = getattr(self, "_update_manual", False)

        if tag is None:
            if manual:
                QMessageBox.information(
                    self, self.tr("Check for Updates"),
                    self.tr("Couldn't reach GitHub to check for updates.\n\n"
                            "This is usually a network problem rather than "
                            "anything wrong with Snipwright."),
                )
            return

        if not U.is_newer(tag, VERSION):
            if manual:
                QMessageBox.information(
                    self, self.tr("Check for Updates"),
                    self.tr("You're running the latest version (%s).") % VERSION,
                )
            return

        settings = self.config.setdefault("settings", {})
        if not manual and settings.get("skipped_version") == str(tag):
            return      # already told about this one and asked not to be again

        box = QMessageBox(self)
        box.setWindowTitle(self.tr("Update available"))
        box.setText(self.tr("Snipwright %s is available. You have %s.")
                    % (tag, VERSION))
        box.setInformativeText(self.tr(
            "Snipwright doesn't update itself - open the releases page to "
            "download it, then extract over your existing folder."
        ))
        open_btn = box.addButton(self.tr("Open releases page"),
                                 QMessageBox.AcceptRole)
        box.addButton(self.tr("Later"), QMessageBox.RejectRole)
        skip_btn = None
        if not manual:
            skip_btn = box.addButton(self.tr("Skip this version"),
                                     QMessageBox.DestructiveRole)
        box.exec()

        clicked = box.clickedButton()
        if clicked is open_btn:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl(page or U.RELEASES_PAGE))
        elif skip_btn is not None and clicked is skip_btn:
            settings["skipped_version"] = str(tag)
            save_config(self.config)

    def show_user_guide(self):
        """Open the in-app User Guide (Help -> User Guide)."""
        from ui.help_dialog import UserGuideDialog
        UserGuideDialog(self).exec()

    def show_about(self):
        """Modal About dialog: app icon, version, GitHub link, and the
        versions of everything Snipwright is running on.

        The versions are there because the Python libraries are pinned but
        other software can still change them - a user's auto-updater, for
        one.  Listing them lets anyone check without Snipwright nagging at
        every start, and a library that differs from the version Snipwright
        was tested with is marked.  "Copy details" puts the list on the
        clipboard for a bug report - always in English, because that is who
        reads the reports.
        """
        import html
        from PySide6.QtWidgets import (
            QApplication,
            QDialog,
            QVBoxLayout,
            QHBoxLayout,
            QLabel,
            QPushButton,
        )
        from utils.components import components, differs
        from utils.icons import app_icon

        url = "https://github.com/infidelus/snipwright"
        email = "snipwright@outlook.com"

        dialog = QDialog(self)
        dialog.setWindowTitle(self.tr("About %s") % APP_NAME)

        layout = QVBoxLayout(dialog)

        icon_label = QLabel()
        icon_label.setPixmap(app_icon().pixmap(72, 72))
        icon_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(icon_label)

        version_line = self.tr("Version %s") % VERSION
        blurb = self.tr(
            "An open-source, Linux-native, frame-accurate video cutter, "
            "heavily inspired by VideoReDo."
        )
        # For people who would rather not use GitHub Discussions.  Outside
        # the f-string below, so lupdate can see the tr() call.
        email_line = self.tr("Questions or problems? Email %s") % (
            f"<a href='mailto:{email}' style='color:#4ea3ff'>{email}</a>")
        body = QLabel(
            "<div style='text-align:center'>"
            f"<h2 style='margin:6px 0 2px 0'>{APP_NAME}</h2>"
            f"<p style='margin:0;color:#9aa0a6'>{version_line}</p>"
            f"<p style='margin:12px 0 2px 0'>{blurb}</p>"
            f"<p style='margin:10px 0 0 0'>"
            f"<a href='{url}' style='color:#4ea3ff'>{url}</a></p>"
            f"<p style='margin:6px 0 0 0'>{email_line}</p>"
            "</div>"
        )
        body.setTextFormat(Qt.RichText)
        body.setOpenExternalLinks(True)
        body.setWordWrap(True)
        body.setAlignment(Qt.AlignCenter)
        layout.addWidget(body)

        # What Snipwright is running on.  English names for the copied
        # report, translated ones for the screen.
        english = {
            "system": "System", "python": "Python", "pyside6": "PySide6",
            "qt": "Qt", "pyav": "PyAV", "pyav_ffmpeg": "FFmpeg inside PyAV",
            "numpy": "numpy",
            "ffmpeg": "FFmpeg program", "mkvmerge": "MKVToolNix",
        }
        shown = dict(english)
        shown.update({
            "system": self.tr("System"),
            "pyav_ffmpeg": self.tr("FFmpeg inside PyAV"),
            "ffmpeg": self.tr("FFmpeg program"),
        })
        rows = components(self.config)
        cells = []
        report = [f"{APP_NAME} {VERSION}"]
        for ident, version, tested in rows:
            if version is None:
                text = self.tr("not found")
                report.append(f"{english[ident]}: not found")
            elif differs(version, tested):
                text = ("<span style='color:#e0a030'>%s</span>" % html.escape(
                    self.tr("%(version)s - tested with %(tested)s")
                    % {"version": version, "tested": tested}))
                report.append(f"{english[ident]}: {version} "
                              f"(tested with {tested})")
            else:
                text = html.escape(version)
                report.append(f"{english[ident]}: {version}")
            cells.append(
                f"<tr><td style='color:#9aa0a6;padding-right:14px'>"
                f"{html.escape(shown[ident])}</td><td>{text}</td></tr>")
        # Outside the f-string: pyside6-lupdate cannot see a tr() call
        # inside one, and the heading would never reach the translators.
        heading = self.tr("Running on")
        details = QLabel(
            f"<p style='margin:10px 0 4px 0;color:#9aa0a6;text-align:center'>"
            f"{html.escape(heading)}</p>"
            f"<table align='center' cellspacing='0' cellpadding='1'>"
            + "".join(cells) + "</table>"
        )
        details.setTextFormat(Qt.RichText)
        details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(details)

        # A little breathing room so OK isn't pressed against the link, and
        # centre it rather than tucking it into the corner.
        layout.addSpacing(12)

        copy_button = QPushButton(self.tr("Copy details"))

        def copy_details():
            QApplication.clipboard().setText("\n".join(report))
            copy_button.setText(self.tr("Copied"))
        copy_button.clicked.connect(copy_details)

        ok_button = QPushButton(self.tr("OK"))
        ok_button.setDefault(True)
        ok_button.clicked.connect(dialog.accept)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(copy_button)
        button_row.addWidget(ok_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        dialog.setMinimumWidth(380)
        dialog.exec()

    def _open_renamer(self):
        """Open the TV Renamer (Extras -> TV Renamer)."""
        from ui.renamer_dialog import RenamerDialog

        dialog = RenamerDialog(self.config, self)
        dialog.exec()

    def _open_film_renamer(self):
        """Open the Film Renamer (Extras -> Film Renamer)."""
        from ui.film_renamer_dialog import FilmRenamerDialog

        dialog = FilmRenamerDialog(self.config, self)
        dialog.exec()

    def _launch_watcher(self):
        """Start the standalone Snipwright Watcher tray app as its own detached
        process.

        If a Watcher is already running we just say so rather than spawning a
        duplicate (the Watcher refuses to start twice itself, but checking here
        means the user gets told why nothing new appeared).
        """
        import os
        import sys
        import subprocess

        from watch.single_instance import watcher_is_running

        if watcher_is_running():
            QMessageBox.information(
                self,
                self.tr("Snipwright Watcher"),
                self.tr("The Snipwright Watcher is already running - look for its icon "
                "in your system tray."),
            )
            return

        watcher_py = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "watcher.py",
        )

        if not os.path.exists(watcher_py):
            QMessageBox.warning(
                self,
                self.tr("Snipwright Watcher"),
                self.tr("Couldn't find watcher.py alongside the application."),
            )
            return

        try:
            # start_new_session detaches it: it outlives the editor and won't
            # receive the editor's signals.
            subprocess.Popen(
                [sys.executable, watcher_py],
                start_new_session=True,
            )
        except Exception as e:
            QMessageBox.warning(
                self,
                self.tr("Snipwright Watcher"),
                self.tr("Couldn't start the Watcher:\n%s") % e,
            )
            return

        QMessageBox.information(
            self,
            self.tr("Snipwright Watcher"),
            self.tr("The Snipwright Watcher has started and now lives in your system "
            "tray."),
        )

    def capture_frame(self):
        """Save the frame on screen as a picture, or put it on the clipboard
        (Edit -> Capture Frame) - see ui/capture_dialog.py.

        Full resolution and corrected to the display shape, as render_frame()
        draws it for the preview - a 16:9 SD broadcast is stored 720 wide
        and would otherwise come out squashed.  The folder follows Settings
        -> Files -> Frame captures, like the other folder settings.
        """
        if not self.frames or not getattr(self, "current_filename", None):
            return
        frame = self.frames[self.current_frame]
        if frame is None:
            return

        from ui.capture_dialog import CaptureFrameDialog
        from media.renderer import capture_image
        stem = os.path.splitext(os.path.basename(self.current_filename))[0]
        # The timecode the editor shows for this frame, so the file name
        # agrees with the Cursor box.  The frame's broadcast timestamp drifts
        # from it on field-coded HD - a couple of frames by 16 minutes.
        stamp = frame_to_timecode(self.current_frame).replace(":", ".")
        folder = (self._start_dir("capture")
                  or os.path.dirname(self.current_filename))
        settings = self.config.setdefault("settings", {})
        dialog = CaptureFrameDialog(
            os.path.join(folder, f"{stem} - {stamp}.png"),
            settings.get("capture_to", "file") == "clipboard",
            settings.get("capture_deinterlace", True),
            bool(getattr(frame, "interlaced_frame", False)),
            self)
        if dialog.exec() != QDialog.Accepted:
            return
        settings["capture_to"] = ("clipboard" if dialog.to_clipboard()
                                  else "file")
        settings["capture_deinterlace"] = dialog.deinterlace()
        save_config(self.config)

        try:
            image = capture_image(frame, self.container, dialog.deinterlace())
        except Exception:
            log.exception("Capture Frame: could not render the frame")
            image = None
        if image is None or image.isNull():
            QMessageBox.warning(
                self, self.tr("Capture Frame"),
                self.tr("This frame could not be captured."))
            return

        if dialog.to_clipboard():
            QApplication.clipboard().setImage(image)
            done = self.tr("Frame copied to the clipboard")
            where = "the clipboard"
        else:
            path = os.path.expanduser(dialog.path())
            if not path:
                return
            if not os.path.splitext(path)[1]:
                path += ".png"
            fmt = ("JPEG" if path.lower().endswith((".jpg", ".jpeg"))
                   else "PNG")
            if not image.save(path, fmt, 95 if fmt == "JPEG" else -1):
                QMessageBox.warning(
                    self, self.tr("Capture Frame"),
                    self.tr("The picture could not be saved to %s.") % path)
                return
            self._remember_dir("capture", path)
            done = self.tr("Frame saved to %s") % path
            where = path
        log.info("Captured frame %d (%dx%d%s) to %s", self.current_frame,
                 image.width(), image.height(),
                 ", deinterlaced" if dialog.deinterlace()
                 and getattr(frame, "interlaced_frame", False) else "",
                 where)
        self.statusBar().showMessage(done, 5000)
        self._status_hold_until = time.monotonic() + 5.0

    def set_reference_frame(self):
        """Hold the frame on screen in the Reference Frame panel (Edit ->
        Set Reference Frame) - see ui/reference_frame.py."""
        if not self.frames or not getattr(self, "current_filename", None):
            return
        frame = self.frames[self.current_frame]
        if frame is None:
            return
        from media.renderer import capture_image
        from ui.reference_frame import ReferenceFramePanel
        try:
            image = capture_image(frame, self.container, True)
        except Exception:
            log.exception("Set Reference Frame: could not render the frame")
            image = None
        if image is None or image.isNull():
            return
        panel = getattr(self, "_reference_panel", None)
        if panel is None:
            panel = ReferenceFramePanel(self, self._reference_slot)
            self._reference_panel = panel
        # The editor's own timecode for the frame, so the label reads what
        # the Cursor box showed - not the broadcast timestamp, which drifts
        # from it on field-coded HD.
        panel.set_reference(
            self.current_frame, image,
            frame_to_timecode(self.current_frame),
            frame)
        if not panel.is_open():
            docked = self.config.get("settings", {}).get(
                "reference_docked", True)
            panel.open_panel(docked)
        log_verbose("Reference frame set to %d", self.current_frame)

    def reference_compare_frame(self):
        """The decoded frame at the cursor, for the Reference Frame panel to
        compare - from the cache of recent frames when it is there, which
        after a step it always is; a cold jump decodes it once."""
        if not self.frames:
            return None
        try:
            return self.frames[self.current_frame]
        except Exception:
            return None

    def remember_reference_docked(self, docked):
        """Keep the Reference Frame panel docked or floating next time."""
        self.config.setdefault("settings", {})["reference_docked"] = bool(
            docked)
        save_config(self.config)

    def reference_panel_changed(self):
        """The Reference Frame panel opened, closed, docked or floated."""
        self._fit_scene_list()

    def _fit_scene_list(self):
        """Keep the scene list's bottom edge level with the preview's, less
        the Reference Frame panel when it is docked above the list."""
        height = self.preview.height()
        panel = getattr(self, "_reference_panel", None)
        if panel is not None and panel.is_docked() and panel.isVisible():
            # The panel's own height plus the layout's gap below it.
            height -= panel.sizeHint().height() + 6
        self.scene_list.setMaximumHeight(max(60, height))

    def _select_audio_track(self, n):
        """Play the n-th audio track, from the current point if playing."""
        audio = getattr(self, "audio", None)
        if audio is None or not audio.set_audio_track(n):
            return
        tracks = audio.tracks.get("audio") or []
        if 0 <= n < len(tracks):
            self.statusBar().showMessage(
                self.tr("Playing audio track %d: %s")
                % (n + 1, self._stream_label(tracks[n])), 4000)
            # update_timecode() clears the status bar on every frame.
            self._status_hold_until = time.monotonic() + 4.0
        self._resync_audio()

    def show_program_info(self):
        """Show the open file's stream/format details (Tools -> Show Video
        Programme Info)."""
        path = self.current_filename or self.original_source
        if not path:
            return

        from ui.program_info_dialog import ProgramInfoDialog

        frame_count = len(self.frames) if self.frames else None
        dialog = ProgramInfoDialog(path, frame_count, self.fps, self)
        dialog.exec()

        # Pull focus back so the navigation keys keep working afterwards.
        self.setFocus()

    def show_trim_copy(self):
        """Open the Trim and Copy Source File dialog (Tools -> Trim and Copy
        Source File), pre-filled with the open recording if there is one."""
        from ui.trim_copy_dialog import TrimCopyDialog

        source = self.current_filename or self.original_source
        dialog = TrimCopyDialog(
            source,
            self.index,
            self.selection,
            source_dir=self._start_dir("open"),
            output_dir=self._start_dir("export"),
            parent=self,
        )
        dialog.exec()

        # Pull focus back so the navigation keys keep working afterwards.
        self.setFocus()

    def open_log_folder(self):
        """Open the folder containing the log files in the system file
        manager, so the current log is easy to find when reporting a problem."""
        from utils.applog import log_directory
        from utils.open_path import open_path

        directory = log_directory()
        if directory is None:
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.information(
                self,
                self.tr("Logs"),
                self.tr("No log folder is available yet."),
            )
            return

        log.info("Opening log folder: %s", directory)
        open_path(directory)

    def _translate_wine_path(self, win_path):
        """Translate a Windows path (e.g. H:\\dir\\file.ts) to a Linux path
        using the WINE drive mappings in ~/.wine/dosdevices, if present.

        Returns the translated path, or None if it can't be resolved.
        """
        win_path = win_path.strip()
        if len(win_path) < 2 or win_path[1] != ":":
            return None

        drive = win_path[0].lower()
        rest = win_path[2:].lstrip("\\/").replace("\\", "/")

        dev = os.path.join(
            os.path.expanduser("~"),
            ".wine",
            "dosdevices",
            f"{drive}:",
        )

        if not os.path.exists(dev):
            return None

        try:
            target = os.path.realpath(dev)
        except OSError:
            return None

        candidate = os.path.join(target, rest)
        return candidate

    def restore_default_window_size(self):
        """Un-maximise (if needed) and resize the window to the built-in
        default.  Handy when you've dragged it around and want it back."""
        from config.defaults import DEFAULT_CONFIG

        win = DEFAULT_CONFIG.get("window", {})
        self.showNormal()
        self.resize(
            int(win.get("width", 1400)),
            int(win.get("height", 900)),
        )

    def open_settings(self):
        from ui.settings_dialog import SettingsDialog
        from config.loader import CONFIG_FILE, CONFIG_DIR, ensure_config

        # Default log folder when none is set: the app config directory.
        default_log_folder = str(CONFIG_DIR)

        # Remember the language so we can offer a restart if it's changed (a
        # language switch only takes full effect on the next launch).
        old_language = self.config.get("settings", {}).get("language", "en")

        dialog = SettingsDialog(
            self.config,
            CONFIG_FILE,
            default_log_folder,
            self,
        )

        result = dialog.exec()

        if result == QDialog.Accepted:
            self.config = dialog.result_config()
            save_config(self.config)
            # open_video / export read self.config each time, so the new
            # paths take effect immediately - no restart needed.
            apply_tool_paths(self.config)
            # Re-check the tool paths now, so setting a bad one is flagged at
            # once rather than only on the next Open.
            self._warned_missing_tools = False
            self._warn_if_tools_missing()
            self._reconfigure_logging()
            self._apply_frame_type_display()
            self._apply_charms()
            self._apply_thumbnails()
            self._apply_shortcut_changes()
            self._apply_theme()
            self._apply_tooltip_setting()
            self._apply_jump_settings()
            self._apply_edit_mode_now()
            self._apply_sound_settings()
            self._prompt_language_restart(old_language)

        elif result == SettingsDialog.EDITED_EXTERNALLY:
            # The user edited config.json directly (or restored defaults); reload
            # it from disk so the running app picks up the change.  Shortcut
            # clashes are caught in the editor at save time, so there's nothing
            # to re-check here.
            self.config = ensure_config()
            apply_tool_paths(self.config)
            self._reconfigure_logging()
            self._apply_frame_type_display()
            self._apply_charms()
            self._apply_thumbnails()
            self._apply_shortcut_changes()
            self._apply_theme()
            self._apply_tooltip_setting()
            self._apply_jump_settings()
            self._apply_edit_mode_now()
            self._apply_sound_settings()
            self._prompt_language_restart(old_language)

    def _apply_sound_settings(self):
        """Settings > Sound, taking effect from the next Play."""
        s = self.config.get("settings", {})
        try:
            self._audio_offset = float(s.get("audio_latency_ms", 0)) / 1000.0
        except (TypeError, ValueError):
            self._audio_offset = 0.0
        audio = getattr(self, "audio", None)
        if audio is not None:
            audio.allow_output_delay = bool(s.get("allow_output_delay", True))

    def _prompt_language_restart(self, old_language):
        """If the interface language was changed, tell the user it needs a
        restart and offer to do it for them."""
        new_language = self.config.get("settings", {}).get("language", "en")
        if new_language == old_language:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle(self.tr("Language changed"))
        box.setText(self.tr(
            "The interface language will change when Snipwright is restarted."
        ))
        box.setInformativeText(self.tr("Restart now?"))
        restart_btn = box.addButton(
            self.tr("Restart now"), QMessageBox.AcceptRole
        )
        box.addButton(self.tr("Later"), QMessageBox.RejectRole)
        box.setDefaultButton(restart_btn)
        box.exec()
        if box.clickedButton() is restart_btn:
            self._restart_application()

    def _restart_application(self):
        """Relaunch Snipwright.  The restart goes through the normal window close,
        so any unsaved project or running batch is handled first; if the user
        cancels at one of those prompts, the restart is abandoned and the app
        stays open."""
        self._restart_after_close = True
        self.close()
        # Still visible means the close was cancelled - don't restart later.
        if self.isVisible():
            self._restart_after_close = False

    def _apply_theme(self):
        """Re-apply the chosen appearance (System / Light / Dark) live.

        After swapping the palette we clear the icon cache and ask every widget
        that knows how (the transport panel and controls) to re-colour its
        readouts and reload its icons, so the whole interface updates without a
        restart.
        """
        try:
            from PySide6.QtWidgets import QApplication
            from ui.theme import apply_theme
            from utils.icons import clear_cache
            mode = self.config.get("settings", {}).get("theme", "system")
            app = QApplication.instance()
            apply_theme(app, mode, wrap_style=_SlowTooltipStyle)
            # Cached icons were rendered in the previous theme's colour; drop
            # them so they re-render, then refresh the widgets that hold them.
            clear_cache()
            for widget in app.allWidgets():
                refresh = getattr(widget, "refresh_theme", None)
                if callable(refresh):
                    try:
                        refresh()
                    except Exception:
                        pass
        except Exception:
            pass

    def _apply_shortcut_changes(self):
        """Re-bind keyboard shortcuts and rebuild the menus from the current
        config, so changes made in Settings (or a hand-edited config file) take
        effect immediately - no restart needed.

        The key dispatcher caches the shortcut map, and the menu hints are read
        once when each action is created, so both are rebuilt here against the
        now-current self.config.  build_menu only adds menus, so the bar is
        cleared first to avoid stacking a second copy.
        """
        self.keys = ShortcutManager(self.config)
        self.menuBar().clear()
        self.build_menu()

    def _reconfigure_logging(self):
        """Re-apply logging config (called after the log folder / retention may
        have changed in Settings).  Best-effort.
        """
        try:
            from utils.applog import configure_logging, is_verbose

            was_verbose = is_verbose()

            configure_logging(
                self.config.get("paths", {}).get("log_folder", ""),
                self.config.get("settings", {}).get("log_max_age_days", 30),
                self.config.get("settings", {}).get("verbose_logging", False),
                max_files=self.config.get("settings", {}).get(
                    "log_max_files", 30),
            )

            now_verbose = is_verbose()

            # Only on a change, so opening Settings and clicking OK does not
            # add a line every time.  Startup states it too, but people
            # usually switch it on mid-session and carry straight on, which
            # left the log with no record of when it changed.
            if now_verbose != was_verbose:
                log.info(
                    "Verbose logging: %s",
                    "on" if now_verbose else "off",
                )
        except Exception:
            pass

    def _apply_frame_type_display(self):
        """Push the frame-type display setting to the thumbnail bar and preview.

        Mode is one of "none"/"thumbnails"/"preview"/"both"; thumbnails show the
        badge for "thumbnails"/"both", the preview for "preview"/"both".
        """
        mode = self.config.get("settings", {}).get("frame_type_display", "none")
        self.thumbnail_bar.set_frame_type_display(mode)
        self._show_preview_frame_type = mode in ("preview", "both")
        if not self._show_preview_frame_type:
            self.preview._ft_letter = ""
        self.preview.update()

    # -- View menu --------------------------------------------------------

    def _notify_batch_finished(self, completed, failed, held, cancelled):
        """Tell the desktop the batch has ended - run out, or stopped.

        The same kind of notification the Watcher sends.  The editor has no
        tray icon of its own, and Qt delivers notifications through one, so
        an icon is shown just long enough to send it and then removed.
        Off with Settings > General > "Notify me when a batch finishes".
        """
        if not self.config.get("settings", {}).get("notify_batch_done", True):
            return
        from PySide6.QtWidgets import QSystemTrayIcon
        from ui.batch_manager import batch_summary
        from utils.icons import app_icon
        from batch.job import QUEUED

        waiting = sum(1 for j in self.batch_controller.jobs
                      if j.status == QUEUED)
        head, counts = batch_summary(completed, failed, held, cancelled,
                                     waiting)
        log.info("Batch %s: %d done, %d need review, %d failed, %d queued",
                 "stopped" if cancelled else "finished",
                 completed, held, failed, waiting)
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        old = getattr(self, "_notify_tray", None)
        if old is not None:
            old.hide()
            old.deleteLater()
        tray = QSystemTrayIcon(app_icon(), self)
        self._notify_tray = tray
        tray.show()
        if tray.supportsMessages():
            tray.showMessage(head, counts[:1].upper() + counts[1:],
                             app_icon(), 10000)
        # Long enough for the message to be read and clicked; then the icon
        # goes, so the editor does not leave a stray one in the tray.
        QTimer.singleShot(15000, tray.hide)

    def _apply_charms(self):
        """Rebuild the Charms bar from the config and show or hide it.

        The bar pops out of the window's right-hand side: in an ordinary
        window, showing it widens the window by the bar's width and hiding
        it gives that back, so nothing already in the window moves or
        changes size.  The user's request: the thumbnails must always stay
        the same size, and taking the bar's width from the editor was
        shrinking them.  A maximised or full-screen window cannot grow, so
        there the bar takes its width from the editor - the thumbnails
        still keep their size (see ThumbnailBar), the strip shows fewer.
        """
        bar = getattr(self, "charms_bar", None)
        if bar is None:
            return
        bar.rebuild(self.config)
        want = bool(self.config.get("settings", {}).get("show_charms", False))
        bar.setVisible(want)
        now = bar.sizeHint().width() if want else 0
        before = getattr(self, "_charms_width", 0)
        self._charms_width = now
        # Only once the window is on screen: at start-up the saved size
        # already includes the bar if it was showing at the last close.
        if now != before and self.isVisible() and not (
                self.isMaximized() or self.isFullScreen()):
            self._grow_right(now - before)

    def _grow_right(self, delta):
        """Widen (or narrow) the window by delta, keeping it on screen.

        Grows to the right; if that would run off the screen, the window
        moves left by the overflow instead, as far as the screen's left
        edge allows.
        """
        geo = self.geometry()
        width = max(self.minimumWidth(), geo.width() + delta)
        screen = self.screen() or QApplication.primaryScreen()
        x = geo.x()
        if screen is not None and delta > 0:
            avail = screen.availableGeometry()
            overflow = (x + width) - (avail.x() + avail.width())
            if overflow > 0:
                x = max(avail.x(), x - overflow)
        self.setGeometry(x, geo.y(), width, geo.height())

    def _apply_thumbnails(self):
        bar = getattr(self, "thumbnail_bar", None)
        if bar is None:
            return
        want = bool(self.config.get("settings", {}).get("show_thumbnails", True))
        if want == (not bar.isHidden()):
            return
        bar.setVisible(want)
        if want:
            # Nothing was decoded while it was hidden - see refresh().
            bar.refresh()

    def _save_view_setting(self, key, value):
        self.config.setdefault("settings", {})[key] = value
        try:
            save_config(self.config)
        except Exception:
            log.exception("Could not save the %s setting", key)

    def set_charms_visible(self, visible):
        self._save_view_setting("show_charms", bool(visible))
        self._apply_charms()

    def set_thumbnails_visible(self, visible):
        self._save_view_setting("show_thumbnails", bool(visible))
        self._apply_thumbnails()

    def set_thumbnail_interval(self, seconds):
        self._save_view_setting("thumbnail_interval", seconds)
        self.thumbnail_bar.set_interval(seconds)
        self._check_interval_action()

    def zoom_thumbnails(self, direction):
        """Step the thumbnail interval: +1 zooms out (wider), -1 in."""
        from ui.thumbnail_bar import INTERVAL_CHOICES
        choices = list(INTERVAL_CHOICES)
        pos = choices.index(self.thumbnail_bar.interval)
        pos = max(0, min(len(choices) - 1, pos + direction))
        self.set_thumbnail_interval(choices[pos])

    def set_thumbnail_spacing(self, pixels):
        self._save_view_setting("thumbnail_spacing", pixels)
        self.thumbnail_bar.set_spacing(pixels)

    def set_waveform_colour(self, colour):
        from ui.waveform_strip import valid_colour
        colour = valid_colour(colour)
        self._save_view_setting("waveform_colour", colour)
        self.thumbnail_bar.waveform.set_colour(colour)

    def choose_waveform_colour(self):
        """View > Waveform Colour > Custom…: any colour, from the picker."""
        from PySide6.QtGui import QColor
        from PySide6.QtWidgets import QColorDialog
        from ui.waveform_strip import COLOUR_CHOICES
        current = QColor(self.thumbnail_bar.waveform.colour)
        chosen = QColorDialog.getColor(current, self,
                                       self.tr("Waveform Colour"))
        if chosen.isValid():
            self.set_waveform_colour(chosen.name())
        # Tick whichever entry now matches - a preset if the picker landed
        # on one, Custom otherwise, or back where it was if cancelled.
        now = self.thumbnail_bar.waveform.colour
        presets = [v for _k, v in COLOUR_CHOICES]
        for act in self._colour_group.actions():
            if act is self._custom_colour_action:
                act.setChecked(now not in presets)
        if now in presets:
            pos = presets.index(now)
            self._colour_group.actions()[pos].setChecked(True)

    def set_waveform_scale(self, scale):
        from ui.waveform_strip import valid_scale
        scale = valid_scale(scale)
        self._save_view_setting("waveform_scale", scale)
        self.thumbnail_bar.waveform.set_scale(scale)

    def set_waveform_visible(self, visible):
        self._save_view_setting("show_waveform", bool(visible))
        bar = getattr(self, "thumbnail_bar", None)
        if bar is not None:
            bar.set_waveform_visible(visible)

    def set_picture_type(self, mode):
        self._save_view_setting("frame_type_display", mode)
        self._apply_frame_type_display()

    def toggle_full_screen(self):
        """The whole window full screen, and back to how it was.

        The full-screen flag is added to and taken off the window's state
        rather than switching states outright, so a maximised window stays
        maximised underneath.  showFullScreen() then showMaximized() did end
        up maximised, but by way of the window's restored size: on Cinnamon
        it visibly shrank and then re-maximised, which reads as the window
        refusing to come out of full screen (found on the first day of
        use).  Measured on his desktop with a sampling test window: the
        old route passed through 700x400 on its way back to 2560x1368; this
        one goes straight there.
        """
        state = self.windowState()
        if state & Qt.WindowFullScreen:
            self.setWindowState(state & ~Qt.WindowFullScreen)
        else:
            self._maximised_before_full_screen = self.isMaximized()
            self.setWindowState(state | Qt.WindowFullScreen)
        action = getattr(self, "_fullscreen_action", None)
        if action is not None:
            action.setChecked(self.isFullScreen())

    def _set_preview_frame_type(self, letter):
        """Record the current preview frame's picture type and repaint the
        overlay (no-op when the preview badge is off)."""
        letter = letter if self._show_preview_frame_type else ""
        if getattr(self.preview, "_ft_letter", "") != letter:
            self.preview._ft_letter = letter
            self.preview.update()

    def _preview_paint_event(self, event):
        # Draw the video frame as usual, then overlay the picture-type letter
        # in the top-left corner if the preview badge is enabled.
        self._preview_default_paint(event)

        letter = getattr(self.preview, "_ft_letter", "")
        if not letter:
            return

        from PySide6.QtGui import QColor, QFont, QPainter

        colours = {
            "IDR": QColor("#37d67a"),
            "I": QColor("#37d67a"),
            "P": QColor("#f5a623"),
            "B": QColor("#9bb4d4"),
        }
        colour = colours.get(letter, QColor("#e0e0e0"))

        painter = QPainter(self.preview)
        try:
            font = QFont()
            font.setPixelSize(22)
            font.setBold(True)
            painter.setFont(font)

            metrics = painter.fontMetrics()
            pad = 4
            box_w = metrics.horizontalAdvance(letter) + pad * 2
            box_h = metrics.height()

            painter.fillRect(8, 8, box_w, box_h, QColor(0, 0, 0, 150))
            painter.setPen(colour)
            painter.drawText(8 + pad, 8 + metrics.ascent(), letter)
        finally:
            painter.end()

    def _start_dir(self, kind):
        """Return the directory a file dialog of the given kind should start
        in, honouring the user's path settings.

        kind is one of "open", "export", "project", "capture".

        - "fixed" mode: always start in the configured folder (if it exists).
        - "last" mode: start in the last-used folder; if none has been
          recorded yet, fall back to the configured folder (if set); failing
          that, the OS default (empty string).
        """
        paths = self.config.get("paths", {})
        mode = paths.get(f"{kind}_mode", "last")
        fixed = paths.get(f"{kind}_folder", "")
        last = paths.get(f"last_{kind}", "")

        if mode == "fixed":
            if fixed and os.path.isdir(fixed):
                return fixed
            # Configured folder missing/invalid - fall back gracefully.
            if last and os.path.isdir(last):
                return last
            return ""

        # "last" mode.
        if last and os.path.isdir(last):
            return last
        if fixed and os.path.isdir(fixed):
            return fixed
        return ""

    def _remember_dir(self, kind, chosen_path):
        """Store the folder of a chosen file as the last-used folder for the
        given kind, when that kind is in 'remember last used' mode."""
        if not chosen_path:
            return
        paths = self.config.setdefault("paths", {})
        if paths.get(f"{kind}_mode", "last") == "last":
            folder = os.path.dirname(chosen_path)
            if folder:
                paths[f"last_{kind}"] = folder
                save_config(self.config)

    # ---------------------------------------------------------------- #
    # Filename helpers
    # ---------------------------------------------------------------- #

    def _clean_basename(self, path):
        """The recording's name with extension and any QSF/temp decoration
        stripped, e.g. '/tmp/Movie - QSF.ts' -> 'Movie'.  Used so exported
        and QSF'd files are named after the original recording, never after a
        working copy."""
        base = os.path.splitext(os.path.basename(path or ""))[0]
        for prefix in (
                "snipwright-manual-fix-",
                "snipwright-export-fix-",
                "snipwright-",
        ):
            if base.startswith(prefix):
                base = base[len(prefix):]
                break
        for suffix in (" - QSF", " - fixed", " - edited"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        return base

    def _original_base(self):
        """Clean base name of the original recording, falling back to whatever
        is currently loaded if no original was recorded."""
        src = (
            getattr(self, "original_source", None)
            or self.current_filename
            or ""
        )
        return self._clean_basename(src)

    def _dedup_path(self, directory, filename):
        """Full path for `filename` in `directory`, appending ' (2)', ' (3)' …
        before the extension if a file with that exact name already exists, so
        an export never silently overwrites a previous one."""
        root, ext = os.path.splitext(filename)
        candidate = os.path.join(directory, filename)
        n = 2
        while os.path.exists(candidate):
            candidate = os.path.join(directory, f"{root} ({n}){ext}")
            n += 1
        return candidate

    def _log_source_info(self, filename):
        """Log a concise, ffprobe-style summary of the opened source, so a
        troubleshooting log shows exactly what kind of file is involved
        (container, codecs, stream layout and seek-relevant timing)."""
        try:
            import av
            with av.open(filename) as c:
                dur = float(c.duration) / 1e6 if c.duration else 0.0
                log.info(
                    "source: format=%s duration=%.1fs streams=%d",
                    getattr(c.format, "name", "?"), dur, len(c.streams),
                )
                for s in c.streams:
                    cc = s.codec_context
                    if s.type == "video":
                        log.info(
                            "  video[%d] %s profile=%s %sx%s field=%s "
                            "tb=%s start=%s",
                            s.index, cc.name, getattr(cc, "profile", None),
                            getattr(cc, "width", None),
                            getattr(cc, "height", None),
                            getattr(cc, "field_order", None),
                            s.time_base, s.start_time,
                        )
                    elif s.type == "audio":
                        log.info(
                            "  audio[%d] %s profile=%s %sHz %sch tb=%s start=%s",
                            s.index, cc.name, getattr(cc, "profile", None),
                            getattr(cc, "sample_rate", None),
                            getattr(cc, "channels", None),
                            s.time_base, s.start_time,
                        )
        except Exception as exc:
            log.info("source: could not probe %s (%s)", filename, exc)

    def open_video(self):

        # Multi-select: one file opens as always; several offer the VideoReDo
        # flow - add each file, whole, to the Joiner list.
        filenames, _ = (
            QFileDialog
            .getOpenFileNames(
                self,
                self.tr("Open Video"),
                self._start_dir("open"),
                video_open_filter()
            )
        )

        if not filenames:
            return

        self._remember_dir("open", filenames[0])
        if len(filenames) == 1:
            self._open_video_path(filenames[0])
        else:
            self._add_files_to_joiner(filenames)

    def _warn_if_tools_missing(self):
        """Warn once per session about ffmpeg/ffprobe problems.

        Covers both a tool that can't be found at all and a configured path
        that points at a missing file (silently ignored otherwise).  The
        preview needs neither tool, but export, join and stream probing do -
        so flagging it on open gives the user a chance to fix it in Settings
        before it bites at export time.
        """
        if getattr(self, "_warned_missing_tools", False):
            return
        issues = tool_issues(self.config)
        if not issues:
            return
        self._warned_missing_tools = True
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.warning(
            self, self.tr("External tools"),
            self.tr("The preview works without them, but exporting, joining and "
            "showing stream info need ffmpeg and ffprobe.\n\n") + "\n\n".join(issues),
        )

    # Accepted extensions for drag-and-drop (lower-case, with the dot).
    # .bin is Tvheadend's name for a recording it could not identify as it
    # began; the contents are a transport stream.
    _DND_EXTS = (".ts", ".m2ts", ".mkv", ".mp4", ".mov", ".avi", ".mpg",
                 ".mpeg", ".bin", ".vprj", ".swproj", ".edl")

    def _dropped_paths(self, mime):
        """Local file paths from a drop's MIME data whose extensions we accept,
        in the order they were dropped."""
        paths = []
        for url in mime.urls():
            p = url.toLocalFile()
            if p and os.path.splitext(p)[1].lower() in self._DND_EXTS:
                paths.append(p)
        return paths

    def dragEnterEvent(self, event):
        """Accept the drag only if it carries files we can open - so the cursor
        shows the right feedback and unrelated drags are ignored."""
        if event.mimeData().hasUrls() and self._dropped_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        """Open dropped files: a single video (or .vprj) opens in the editor,
        several videos go to the joiner - the same routing as Open Video."""
        paths = self._dropped_paths(event.mimeData())
        if not paths:
            event.ignore()
            return
        event.acceptProposedAction()

        # A single .vprj project loads through the project loader; a single
        # video opens in the editor; multiple videos fill the joiner.  (A mixed
        # or multi-.vprj drop just opens the first item, the least surprising
        # thing to do.)
        if len(paths) == 1:
            path = paths[0]
            self._remember_dir("open", path)
            if path.lower().endswith((".vprj", ".swproj")):
                self.load_project_file(path)
            elif path.lower().endswith(".edl"):
                self.load_edl_file(path)
            else:
                self._open_video_path(path)
            return

        videos = [p for p in paths
                  if not p.lower().endswith((".vprj", ".swproj", ".edl"))]
        if len(videos) == 1:
            self._remember_dir("open", videos[0])
            self._open_video_path(videos[0])
        elif videos:
            self._remember_dir("open", videos[0])
            self._add_files_to_joiner(videos)

    def _open_video_path(self, filename):
        """Open a video by path - shared by Open Video and the Recent menu."""
        if not os.path.exists(filename):
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.warning(
                self, self.tr("Open Video"),
                self.tr("That file no longer exists:\n%s") % filename,
            )
            self._forget_recent(filename)
            return

        # Heads-up (once per session) if ffmpeg/ffprobe can't be found: the
        # preview needs neither, but export/join/probe do, so flag it now rather
        # than let it surprise the user at export time.
        self._warn_if_tools_missing()

        # Warn before discarding unsaved scene edits from the current video.
        if not self._confirm_discard_changes(self.tr("Open Video")):
            return

        self._remember_recent(filename)

        # A freshly opened video starts with no scenes (the per-file reset
        # doesn't touch the cut list, so clear it explicitly here).
        self.selection.clear_all()
        self.scenes.markers = []

        # This is a brand-new video, not a loaded project, so forget any project
        # file the previous video was associated with - otherwise Ctrl+P (Save
        # Project) would silently overwrite that earlier video's .vprj.
        self.current_project_path = None

        # Remember the original recording the user chose, so exported/QSF'd
        # files are always named after it - never after a /tmp working copy
        # that a Quick Stream Fix loads in its place.
        self.original_source = filename

        #
        # If "Quick Stream Fix on open" is enabled, repair to /tmp first and
        # load the repaired copy; otherwise load the file directly.
        #

        qsf_on_open = (
            self.config
            .get("settings", {})
            .get("qsf_on_open", False)
        )

        if qsf_on_open:
            self._open_with_qsf(filename)
        else:
            self._load_file(filename)

    def _load_file(self, filename):
        #
        # Tear down any previously open media and its per-file state, so
        # opening a second file never inherits the first file's cuts.
        #

        log.info("Opening video: %s", filename)
        self._log_source_info(filename)
        self._bump_load_generation()

        self._reset_media_state()

        self.current_filename = filename

        # The file just left may be a working copy that has been saved from.
        # After current_filename is set, so the file being opened is safe.
        self._tidy_saved_copies()

        # The sound waveform's pass over the file starts now, beside the
        # indexing below, rather than waiting for it (see begin()).
        self.thumbnail_bar.waveform.begin(filename)

        #
        # Build (or load from cache) the frame index off the UI thread.
        #

        index, builder = get_or_build_index(
            filename,
            self,
        )

        if index is not None:
            #
            # Cache hit - ready immediately.
            #
            self._on_index_ready(index)
            return

        #
        # Cache miss - build with a progress bar.
        #

        self.index_builder = builder

        self.index_progress.setRange(
            0,
            100,
        )

        self.index_progress.setValue(
            0
        )

        # %p is the progress bar's own placeholder, filled in by Qt.
        self.index_progress.setFormat(
            self.tr("Indexing… %p%")
        )

        self.index_progress.show()

        self.statusBar().showMessage(
            self.tr("Indexing video…")
        )

        #
        # Estimate total frames from duration so the bar is determinate.
        #

        self._estimated_frames = (
            self._estimate_frame_count(
                filename
            )
        )

        builder.progress.connect(
            self._on_index_progress
        )

        builder.finished_index.connect(
            self._on_index_ready
        )

        builder.failed.connect(
            self._on_index_failed
        )

        builder.start()

    def close_video(self):
        """Unload the current video and return the UI to its empty state."""

        if not self.frames:
            return

        # Warn before discarding unsaved scene edits.
        if not self._confirm_discard_changes(self.tr("Close Video")):
            return

        self._reset_media_state()
        self._bump_load_generation()

        #
        # Empty the cut list and markers (the per-file reset doesn't touch
        # them) and forget the filenames BEFORE refreshing the widgets, so the
        # scene list clears and the title drops back to the bare app name with
        # no stale "*filename".
        #

        self.selection.clear_all()
        self.scenes.markers = []

        self.current_filename = None
        self.current_project_path = None
        self.original_source = None

        #
        # Refresh the widgets back to their empty (no-video) appearance.  The
        # video preview keeps its last pixmap until told otherwise, so clear it
        # explicitly; the rest read from the now-empty selection/scenes.
        #

        if hasattr(self, "preview"):
            self.preview.clear()
            self.preview._ft_letter = ""

        self.scene_list.refresh()
        self.scene_bar.update()
        self.thumbnail_bar.refresh()
        self.info_panel.update_info()
        self.update_timecode()

        if hasattr(self, "transport_panel"):
            self.transport_panel.update_transport()

        if hasattr(self, "transport_controls"):
            self.transport_controls.update_buttons()

        self._set_controls_enabled(False)

        self.audio.clear()
        self._audio_active = False

        # A last sweep for anything still holding the file: an object kept
        # alive only by a reference cycle stays open until Python's
        # collector runs, and an idle editor may not run it before the user
        # tries to delete the file - which on a FUSE share leaves a
        # .fuse_hidden file until Snipwright exits (reported 2026-10-17).
        import gc
        gc.collect()

        # The file just closed may be a working copy that has been saved from.
        self._tidy_saved_copies()

    def _bump_load_generation(self):
        """Note that a different recording (or none) is now open.

        A background job - detection, a Quick Stream Fix - takes its number
        when it starts and applies its result only if it is unchanged.  The
        progress windows block the editor, but a recording handed over by a
        second launch (double-clicking a file) is opened regardless.
        """
        self._load_generation = getattr(self, "_load_generation", 0) + 1

    def _still_open(self, generation, what):
        """True if the recording open when `generation` was taken still is.
        Otherwise logs that `what` finished too late to apply."""
        if generation == getattr(self, "_load_generation", 0):
            return True
        log.info("%s finished after a different recording was opened; its "
                 "result was not applied.", what)
        self.statusBar().showMessage(
            self.tr("%s finished for a recording that is no longer open, so "
                    "its result was not applied.") % what, 8000)
        return False

    def _set_controls_enabled(self, on):
        """Enable/disable the playback, mark and action controls below the
        timeline.  They are off when no video is loaded."""
        self.transport_panel.set_enabled(on)
        self.transport_controls.set_enabled(on)
        self.action_bar.set_enabled(on)
        invert_btn = getattr(self, "invert_btn", None)
        if invert_btn is not None:
            invert_btn.setEnabled(on)

    #
    # Playback state.  `playing` is a property so that every place that starts
    # or stops playback (there are several) keeps the audio in step without
    # each having to remember to do so.
    #

    @property
    def playing(self):
        return getattr(self, "_playing", False)

    @playing.setter
    def playing(self, value):
        value = bool(value)
        changed = value != getattr(self, "_playing", False)
        self._playing = value
        if not value:
            # Any stop - Space, a click, the end - ends a "Play across join".
            self._join_play = None
        if changed:
            # Logged here rather than in the audio path: play_from() only runs
            # when a device is available and the volume is above zero, so a
            # session played on mute recorded nothing at all - which read as
            # verbose logging being broken.
            log_verbose(
                log,
                "playback: %s at frame %s",
                "started" if value else "stopped",
                getattr(self, "current_frame", "?"),
            )

            self._update_audio()
            self._update_playback()

    def _update_playback(self):
        """Start/stop the background playback decoder with the play state."""
        worker = getattr(self, "playback_worker", None)
        if worker is None:
            return
        if self._playing and self.frames:
            worker.start(
                self.current_frame,
                self.preview.width(),
                self.preview.height(),
            )
        else:
            worker.stop_playback()

    def _content_seconds(self, frame):
        """True content time (seconds, 0-based) of a frame, taken from the
        index's real timestamps.  Broadcast/field-coded files are NOT a
        uniform 1/fps apart, so frame/fps can drift several seconds over a
        long file - the index knows the real time, so use it.  Falls back to
        frame/fps only if the index can't answer."""
        idx = getattr(self, "index", None)
        if idx is not None:
            try:
                secs = idx.seconds_of(int(frame))
                if secs is not None:
                    return float(secs)
            except Exception:
                pass
        return int(frame) / (self.fps or 25.0)

    def _update_audio(self):
        """Keep audio playback aligned with the play state.  Audio plays only
        during real-time playback - not while frame-stepping or jumping."""
        audio = getattr(self, "audio", None)
        if audio is None or not audio.available:
            return

        # Silent while the timeline is being dragged: the sound would carry
        # on from where playback was until the mouse is let go, under a
        # picture that follows the drag (reported 2026-12-22).
        # scrub_finish() starts it again from the new place.
        want = bool(self._playing and self.frames and audio.volume() > 0
                    and not getattr(self, "_scrubbing", False))

        if want and not self._audio_active:
            audio.play_from(
                self._content_seconds(self.current_frame)
                + self._audio_offset
            )
            self._audio_active = True
            # The picture's clock starts again with the sound - unmuting
            # during playback comes here too (see transport_step).
            self._play_anchor_time = None
        elif not want and self._audio_active:
            audio.pause()
            self._audio_active = False

    def _resync_audio(self):
        """Re-seek audio to the current frame during playback (after a seek),
        so it carries on from the new position instead of where it was."""
        audio = getattr(self, "audio", None)
        if audio is None or not audio.available or not self._audio_active:
            return
        audio.play_from(
            self._content_seconds(self.current_frame)
            + self._audio_offset
        )
        self._play_anchor_time = None      # restarts with the sound

    def _save_volume(self, value):
        """Persist the playback volume (0-100) to the config."""
        try:
            from config.loader import save_config
            self.config.setdefault("settings", {})["volume"] = int(value)
            save_config(self.config)
        except Exception:
            pass

    def export_video(self):

        if not self.frames or self.index is None:
            QMessageBox.information(
                self,
                self.tr("Export"),
                self.tr("Open a video first."),
            )
            return

        # Fresh export attempt: allow the QSF-and-retry fallback to be offered
        # again if needed.
        self._export_already_fixed = False

        keep_ranges = list(self.selection.ranges)

        if not keep_ranges:
            QMessageBox.information(
                self,
                self.tr("Export"),
                self.tr("No segments marked to keep. Mark at least one "
                "green segment before exporting."),
            )
            return

        # Profile-based Save Video dialog: pick a profile and an output file in
        # one click-and-save step (replaces the old format dropdown + separate
        # file picker).  After a QSF reload we default to the format and
        # destination the user chose for the original attempt.
        from ui.save_video_dialog import SaveVideoDialog

        pending = self._pending_export
        default_container = pending[1] if pending else "match"
        preselect_profile = pending[2] if pending and len(pending) > 2 else None
        source_ext = (
            os.path.splitext(self.original_source or self.current_filename)[1]
            or ".ts"
        )

        if pending and pending[0]:
            suggested = pending[0]
        else:
            export_dir = self._start_dir("export")
            if not export_dir:
                export_dir = os.path.dirname(
                    self.original_source or self.current_filename
                )
            ext = {"mkv": ".mkv", "mp4": ".mp4"}.get(default_container, source_ext)
            # The Save Video dialog de-duplicates per the chosen profile's
            # extension, so pass a plain suggestion here.
            suggested = os.path.join(
                export_dir, "%s%s" % (self._original_base(), ext)
            )

        dialog = SaveVideoDialog(
            self.config, suggested, source_ext, self,
            default_container=default_container,
            preselect_profile=preselect_profile,
            sample_source=getattr(self, "current_filename", "") or "",
        )
        if dialog.exec() != QDialog.Accepted:
            return    # cancelled

        out_path = dialog.result_path()
        profile = dialog.result_profile()
        out_format = profile.container

        # MKV without mkvmerge still works and stays lossless - the audio just
        # lands in a less-portable wrapper (fine for Plex/Jellyfin).  Warn so
        # the choice is informed.
        if out_format == "mkv" and not self._mkvmerge_available():
            reply = QMessageBox.question(
                self,
                self.tr("mkvmerge not found"),
                self.tr("mkvmerge (mkvtoolnix) isn't installed or set in Settings.\n\n"
                "MKV export still works and stays lossless, but the audio is "
                "stored in a less-portable wrapper rather than native AAC.  It "
                "plays in Plex/Jellyfin and other ffmpeg-based players.\n\n"
                "Installing mkvtoolnix - or pointing Settings > Paths at an "
                "mkvmerge - gives the portable, native-AAC result.\n\n"
                "Export to MKV anyway?"),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        # Consume the pending-export defaults once used.
        self._pending_export = None
        self._pending_profile_name = None

        self._remember_dir("export", out_path)

        # Remember which profile was chosen, so if this export turns out to
        # need a Quick Stream Fix first, the Save dialog that reopens after the
        # repair-and-reload can preselect the very same profile - not just its
        # container (which used to land on whichever matching profile happened
        # to be last in the list).
        self._pending_profile_name = profile.name

        self._run_export(
            out_path,
            keep_ranges,
            out_format,
            audio_mode=profile.audio,
            audio_bitrate=profile.audio_bitrate,
            aspect=profile.aspect,
            crop_mode=getattr(profile, "crop_mode", "none"),
            crop=getattr(profile, "crop", (0, 0, 0, 0)),
            resize=getattr(profile, "resize", (0, 0)),
            video_mode=getattr(profile, "video", "copy"),
            encoder_preset=getattr(profile, "preset", "faster"),
            encoder_crf=(profile.effective_crf()
                         if hasattr(profile, "effective_crf") else None),
            audio_sync_ms=getattr(profile, "audio_sync_ms", 0),
            downmix=getattr(profile, "downmix", "keep"),
            level_mode=getattr(profile, "level_mode", "none"),
            level_value=getattr(profile, "level_value", 0.0),
            encoder_gop_seconds=(profile.effective_gop_seconds()
                                 if hasattr(profile, "effective_gop_seconds")
                                 else None),
        )

    def open_profile_manager(self):
        """Open the output-profile manager (Tools -> Manage Profiles)."""
        from ui.profile_manager_dialog import ProfileManagerDialog
        sample = getattr(self, "current_filename", "") or ""
        ProfileManagerDialog(self.config, self, sample_source=sample).exec()

    def open_batch_manager(self):
        """Open (or re-show) the Batch Manager window, non-modally, so a batch
        can run in the background while you keep working."""
        from ui.batch_manager import BatchManagerDialog
        if self._batch_dialog is not None:
            self._batch_dialog.raise_()
            self._batch_dialog.activateWindow()
            return
        dlg = BatchManagerDialog(self, self.batch_controller)
        self._batch_dialog = dlg

        def _forget(_obj=None):
            self._batch_dialog = None
        dlg.destroyed.connect(_forget)
        dlg.show()

    def _write_queue_project(self, keep_ranges, source, base):
        """Write a staging .vprj into the queue folder for `keep_ranges` against
        `source`, and return its path - or None, having explained why not.

        Shared by Queue to Batch and by handing a running export over to the
        Batch Manager, so both stage projects the same way.
        """
        from project.formats import save_project
        from batch.controller import staging_dir

        # The same helper the controller's cleanup uses to decide what is ours
        # to delete.  Two separate constructions of this path would let the
        # editor stage into one folder while the sweep tidied another.
        queue_dir = staging_dir()
        try:
            os.makedirs(queue_dir, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(
                self, self.tr("Queue to Batch"),
                self.tr("Couldn't create the batch queue folder:\n\n%s") % exc,
            )
            return None

        stamp = time.strftime("%Y%m%d-%H%M%S")
        # Always Snipwright's own format, whatever Settings chooses for the
        # user's projects: this file is Snipwright talking to itself, and a
        # .swproj carries exact frame numbers, so the batch cuts exactly
        # where the editor showed - even on a recording whose clock jumps.
        vprj_path = os.path.join(queue_dir, f"{base} - {stamp}.swproj")

        try:
            save_project(
                vprj_path,
                keep_ranges,
                self.scenes.markers,
                source,
                self.index,
                made_by=self._cuts_made_by(),
            )
        except Exception as exc:
            QMessageBox.warning(
                self, self.tr("Queue to Batch"),
                self.tr("The project couldn't be saved for batching:\n\n%s") % exc,
            )
            return None
        # The edit the batch will cut is the user's answer for this recording.
        record_user_answer(source, vprj_path, "batch")
        return vprj_path

    def queue_to_batch(self):
        """Save the current edit as a project and add it to the batch queue
        (VideoReDo's Ctrl+B 'Queue To Batch').

        The project is written into a queue staging folder under the config
        directory and references the file you're actually working from - the
        Quick-Stream-Fixed /tmp copy when you've repaired it, otherwise the
        original recording.  That way the batch cuts the exact stream your cut
        points were made against (a QSF rebases the timeline to zero, so cuts
        made on a repaired file only line up against that same repaired file).

        Note a QSF working copy lives in /tmp for the session only, so queue and
        run the batch in the same session - or use Quick Stream Fix's 'save a
        copy' and work from that durable file - if you need it to survive a
        restart.  The exported file is still named after the original recording
        (the batch strips the ' - QSF' decoration from the working copy's name).
        """
        if not self.frames or self.index is None:
            QMessageBox.information(
                self, self.tr("Queue to Batch"), self.tr("Open a video first.")
            )
            return

        keep_ranges = list(self.selection.ranges)
        if not keep_ranges:
            QMessageBox.information(
                self,
                self.tr("Queue to Batch"),
                self.tr("No segments marked to keep. Mark at least one green segment "
                "before queueing."),
            )
            return


        # Reference the file we're working from: the QSF'd /tmp copy when one is
        # loaded, else the original recording.  The cut points are in this file's
        # timeline, so the batch must cut THIS file - not the raw original, whose
        # timeline a QSF would have shifted.  (The queue .vprj is still named
        # after the original recording for tidiness.)
        source = self.current_filename or self.original_source
        base = self._original_base()
        # Already queued?  Compare the recording rather than the staging file,
        # whose name is time-stamped and so never repeats.  Re-queueing the
        # same recording is legitimate (to try different output settings), so
        # this asks rather than refuses - and asks before writing anything.
        if self.batch_controller.jobs_for_source(source):
            answer = QMessageBox.question(
                self, self.tr("Queue to Batch"),
                self.tr("\"%s\" is already in the batch queue.\n\n"
                        "Add it again?") % base,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                self.statusBar().showMessage(
                    self.tr("Already in the batch queue: %s") % base, 6000)
                return

        vprj_path = self._write_queue_project(keep_ranges, source, base)
        if vprj_path is None:
            return

        # The controller owns the queue and persists it; if a batch is already
        # running, this job is appended live and gets picked up.
        self.batch_controller.add_job(vprj_path)
        profile_name = self.batch_controller.default_profile

        self.statusBar().showMessage(
            self.tr("Queued to batch: %(name)s (%(profile)s). "
                    "Open Tools \u2192 Batch Manager to run it.")
            % {"name": base, "profile": profile_name},
            8000,
        )

        # Cancel: do nothing.

    def _room_to_save(self, short, what="save"):
        """Warn when a drive looks too full for what is about to be written
        (ui/free_space_warning.py).  True to go ahead."""
        from ui.free_space_warning import confirm_room
        return confirm_room(self, short, what)

    def _mkvmerge_available(self):
        """True if mkvmerge can be found - the path set in Settings, or on PATH.
        """
        import shutil
        configured = (
            self.config.get("paths", {}).get("mkvmerge_binary", "") or ""
        ).strip()
        if (configured and os.path.isfile(configured)
                and os.access(configured, os.X_OK)):
            return True
        return shutil.which("mkvmerge") is not None

    def _run_export(
            self,
            out_path,
            keep_ranges,
            out_format,
            audio_mode="copy",
            audio_bitrate=0,
            aspect="source",
            crop_mode="none",
            crop=(0, 0, 0, 0),
            resize=(0, 0),
            video_mode="copy",
            encoder_preset="faster",
            encoder_crf=None,
            encoder_gop_seconds=None,
            audio_sync_ms=0,
            downmix="keep",
            level_mode="none",
            level_value=0.0,
    ):
        from ui.export_dialogs import (
            ExportProgressDialog,
            ExportCompleteDialog,
        )

        # Room for it?  Asked before anything is written, rather than found
        # out when the drive fills an hour into an encode.
        from utils.free_space import save_check
        try:
            est = self.index.estimated_bytes(
                keep_ranges, os.path.getsize(self.current_filename))
        except Exception:
            est = 0
        if not self._room_to_save(save_check(est, out_path)):
            return

        base = os.path.basename(out_path)

        progress = ExportProgressDialog(base, self)

        worker = ExportWorker(
            self.current_filename,
            out_path,
            keep_ranges,
            self.index,
            out_format,
            self,
            audio_mode=audio_mode,
            audio_bitrate=audio_bitrate,
            aspect=aspect,
            crop_mode=crop_mode,
            crop=crop,
            resize=resize,
            video_mode=video_mode,
            encoder_preset=encoder_preset,
            encoder_crf=encoder_crf,
            encoder_gop_seconds=encoder_gop_seconds,
            audio_sync_ms=audio_sync_ms,
            downmix=downmix,
            level_mode=level_mode,
            level_value=level_value,
            markers=list(self.scenes.markers),
        )

        # Keep a reference so the thread isn't garbage-collected.
        self._export_worker = worker

        def _on_progress(info):
            progress.update_progress(info)

        export_source = self.current_filename

        def _on_done(stats):
            progress.close()
            log.info(
                "Export complete: %s",
                stats.get("out_path", out_path)
                if isinstance(stats, dict) else out_path,
            )
            # Deleted when the editor moves on, if the setting says so.
            self._note_saved_copy(export_source)
            # Write a project file (VRD-style) and clear the unsaved flag - a
            # successful export is our save point.
            self._autosave_project_on_export()
            self._mark_saved()
            ExportCompleteDialog(stats, self).exec()
            self._export_worker = None

        def _on_fail(message):
            progress.close()
            log.warning("Export failed: %s", message)
            self._export_worker = None

            # Special case: the export produced no readable video.  This
            # happens on some awkward broadcast streams that Quick Stream Fix
            # can repair.  Offer to repair and reload so the user can check
            # their scene markers and then save.
            if "no readable video" in message.lower() and not getattr(
                self, "_export_already_fixed", False
            ):
                choice = QMessageBox.question(
                    self,
                    self.tr("Export produced no video"),
                    self.tr("The export contained no usable video, so it has "
                    "not been saved. This normally means the recording itself "
                    "is damaged - a signal dropout, or a capture that was "
                    "interrupted.\n\n"
                    "Quick Stream Fix rebuilds the recording's timestamps "
                    "without re-encoding, and usually recovers it. Would you "
                    "like to run it on the source? The repaired file will be "
                    "reloaded with your scene markers so you can check them "
                    "before saving."),
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes,
                )
                if choice == QMessageBox.Yes:
                    self._qsf_and_reload(
                        out_path, keep_ranges, out_format
                    )
                    return

            QMessageBox.warning(
                self,
                self.tr("Export failed"),
                message,
            )

        def _on_cancelled():
            progress.close()
            log.info("Export aborted by user; partial output cleaned up.")
            self._export_worker = None

        worker.progress.connect(_on_progress)
        worker.finished_ok.connect(_on_done)
        worker.failed.connect(_on_fail)
        worker.cancelled.connect(_on_cancelled)

        progress.set_abort_callback(worker.cancel)

        # Offer to hand the export over to the Batch Manager.  Captured now,
        # because the chosen profile is cleared once the export finishes.
        chosen_profile = getattr(self, "_pending_profile_name", None)
        progress.set_batch_callback(
            lambda: self._hand_export_to_batch(
                worker, out_path, keep_ranges, chosen_profile, progress
            )
        )

        worker.start()
        progress.show()

    def _hand_export_to_batch(self, worker, out_path, keep_ranges,
                              profile_name, progress=None):
        """Give a running export to the Batch Manager and let go of it.

        The worker is left completely alone - it carries on encoding to the
        same destination - so nothing is lost and nothing restarts.  All that
        changes is who is listening: the editor's handlers come off, the
        controller's go on, and the work gains a row in the queue.

        Returns True if the handover happened, so the dialog knows to close.
        """
        controller = getattr(self, "batch_controller", None)
        if controller is None:
            return False

        source = self.current_filename or self.original_source
        base = self._original_base()

        vprj_path = self._write_queue_project(keep_ranges, source, base)
        if vprj_path is None:
            return False

        # Take the editor's handlers off first: the completion dialog and the
        # save-point bookkeeping belong to a foreground export, and firing them
        # ten minutes later - very likely over a different recording - would be
        # both wrong and startling.
        for signal in (worker.progress, worker.finished_ok,
                       worker.failed, worker.cancelled):
            try:
                signal.disconnect()
            except (TypeError, RuntimeError):
                pass

        # Carry across where the export has got to, and the estimate itself.
        # A fresh tracker would time the remainder from now while reading a
        # percentage that started minutes ago, and report nonsense.
        percent, phase, eta = 0, "", None
        if progress is not None:
            percent = progress.current_percent()
            phase = progress.current_phase()
            eta = progress.eta_tracker()

        controller.adopt_export(
            worker, vprj_path, profile_name, out_path,
            percent=percent, phase=phase, eta=eta,
        )
        # The controller owns the worker now; dropping our reference here would
        # otherwise be the only thing keeping the thread alive.
        self._export_worker = None

        log.info(
            "Export handed to the Batch Manager: %s -> %s",
            base, out_path,
        )
        self.statusBar().showMessage(
            self.tr("Export moved to the Batch Manager - it carries on in the "
                    "background. Tools → Batch Manager to watch it."),
            8000,
        )
        return True

    def _refresh_scenes_from_selection(self):
        """Push the current selection.ranges out to all the scene UI widgets.

        Used after programmatically replacing the selection (e.g. when scene
        boundaries are remapped onto a repaired file), so the scene list,
        scene bar, thumbnails and info panel all reflect the new ranges.
        """
        self.selection.clear_pending()
        # A loaded project or detection result starts, like a newly opened
        # recording, with the markers on the first and last frames.
        if self.frames:
            self.selection.markers_at_edges(len(self.frames) - 1)
        self.scene_list.refresh()
        self.update_timecode()
        self.scene_bar.update()
        self.draw_thumbnails()
        self.info_panel.update_info()

    def _estimate_frame_count(
            self,
            filename,
    ):
        """Rough total-frame estimate from container duration, for the bar."""
        try:
            container = av.open(filename)
            stream = container.streams.video[0]

            fps = (
                float(stream.average_rate)
                if stream.average_rate
                else 25.0
            )

            seconds = 0.0

            if stream.duration is not None:
                seconds = float(
                    stream.duration * stream.time_base
                )
            elif container.duration is not None:
                seconds = container.duration / 1_000_000

            container.close()

            return max(
                1,
                int(seconds * fps),
            )

        except Exception:
            return 0

    def _on_index_progress(
            self,
            frames_done,
    ):
        if not self._estimated_frames:
            return

        pct = int(
            100 * frames_done / self._estimated_frames
        )

        #
        # Hold at 99% until the build actually finishes.
        #

        self.index_progress.setValue(
            min(99, pct)
        )

    def _on_index_ready(
            self,
            index,
    ):
        self.index = index
        self.fps = index.fps

        # Timecodes (cursor, scene times, durations, .vprj export) must use the
        # file's real rate, or files that aren't 25fps show wrong times.
        from utils.timecode import set_timecode_fps
        set_timecode_fps(index.fps)

        #
        # Keep playback timing in step with the source frame rate.
        #

        self.transport_timer.setInterval(self._playback_interval())

        self.fetcher = FrameFetcher(
            self.current_filename,
            index,
        )

        #
        # render_frame() reads display aspect ratio from this container to
        # correct anamorphic SD; keep it pointed at the fetcher's container.
        #

        self.container = self.fetcher.container

        #
        # The list-like view the rest of the UI reads from.
        #

        self.frames = FrameSequence(
            self.fetcher,
            index,
        )

        self.current_frame = 0

        # The sound waveform under the thumbnails, started in _load_file
        # alongside the indexing; this lines it up with the index.
        self.thumbnail_bar.waveform.attach(self.current_filename, index)

        # The mode takes effect when a video is opened, so point the buttons
        # (and the scene list's columns) at it now - this is what makes a
        # change in Settings show up.
        self._apply_edit_mode()

        # In Cut Mode the whole programme starts selected (green) and pieces
        # are cut out of it, as VideoReDo does.  Applied here because it needs
        # the frame count, and only when nothing is selected yet - so a project
        # being loaded, which brings its own cuts, is never overwritten no
        # matter which order things happen in.
        if (
                self._edit_mode() == "cut"
                and not self.selection.ranges
                and len(self.frames)
        ):
            self.selection.select_all(len(self.frames) - 1)
            # This is the starting state, not a user edit, so it shouldn't
            # count as something to undo back past.
            self.selection.undo_stack.clear()
            self.selection.redo_stack.clear()

        # VideoReDo opens a recording with In on the first frame and Out on
        # the last; the first Mark In or Mark Out then moves one of them.
        # Only when nothing is marked yet, so a project that has already
        # set its own state is left alone whichever order they arrive in.
        if (len(self.frames) and self.selection.pending_in is None
                and self.selection.pending_out is None):
            self.selection.markers_at_edges(len(self.frames) - 1)

        self.index_builder = None

        # Chapters in the source become marks on the timeline.  Files that
        # have been through an encoder often carry them - the upscaling and
        # HEVC workflows both produce MKVs with chapters, and Snipwright's own
        # export writes its marks out as chapters - so without this a file has
        # to be opened in something else, its chapter times read off, and each
        # one re-entered by hand.
        #
        # Only when nothing is marked yet, on the same reasoning as the Cut
        # Mode block above: a project brings its own marks and must not be
        # overwritten whatever order things happen in.
        #
        # Clear the indexing message BEFORE the chapter marks load, not after:
        # loading them shows "Loaded N chapter mark(s)", and the clear used to
        # come a few lines later and wipe it before it could be read - so the
        # count promised since 2.4.0 never appeared.
        self.statusBar().clearMessage()
        if not self.scenes.markers and len(self.frames):
            self._load_chapter_marks()

        #
        # Spin up the background scrub decoder (own fetcher, shared index).
        #

        self._start_scrub_worker()

        self.index_progress.hide()

        #
        # Show the loaded file in the title bar.  This is also the clean
        # baseline for unsaved-change tracking (a project import re-snapshots
        # after it applies its cuts).
        #

        self._mark_saved()

        #
        # File size (MB) for the info panel's size estimates.
        #

        try:
            self.source_size_bytes = os.path.getsize(self.current_filename)
            self.source_size_mb = (
                self.source_size_bytes
                / (1024 * 1024)
            )
        except OSError:
            self.source_size_bytes = 0
            self.source_size_mb = 0.0

        self.update_display()

        self.setFocus()

        # A video is now loaded - enable the playback/mark/action controls.
        self._set_controls_enabled(True)

        # Point the audio player at the loaded file (playback is started later,
        # only when the user actually plays).
        self._audio_active = False
        self.audio.set_source(self.current_filename)

        #
        # If a load was initiated programmatically (e.g. the QSF-and-retry
        # export reloading the repaired file), run its continuation now that
        # the file is fully loaded and consistent.
        #
        pending = getattr(self, "_pending_after_load", None)
        if pending is not None:
            self._pending_after_load = None
            pending(self.index)

    def _load_chapter_marks(self):
        """Turn the source's chapters into marks on the timeline.

        Best-effort throughout: chapters are a convenience, and nothing here
        may stop a file opening or disturb a file that has none.
        """
        try:
            from media.frame_index import read_chapters
            starts = read_chapters(self.current_filename)
        except Exception:
            return

        if not starts:
            return

        last_frame = len(self.frames) - 1
        marks = set()
        for seconds in starts:
            try:
                frame = self.index.index_of_seconds(seconds)
            except Exception:
                continue
            # A chapter at the very start is how encoders say "the beginning",
            # not a point of interest, and a mark on frame 0 is no use for
            # navigation - so skip it.  Anything past the end is skipped too:
            # chapter times come from the container and need not agree with
            # the frames actually present.
            if 0 < frame <= last_frame:
                marks.add(frame)

        if not marks:
            return

        self.scenes.markers = sorted(marks)
        self._refresh_scenes_from_selection()

        # Worth saying: the marks appeared without the user adding them, and
        # the count confirms whether the file carried what was expected.
        self.statusBar().showMessage(
            self.tr("Loaded %s chapter mark(s) from the file.") % len(marks),
            6000,
        )
        self._status_hold_until = time.monotonic() + 6.0

    def _start_scrub_worker(self):

        self.scrub_thread = QThread(self)

        self.scrub_worker = ScrubWorker(
            self.current_filename,
            self.index,
        )

        self.scrub_worker.moveToThread(
            self.scrub_thread
        )

        self.scrub_thread.started.connect(
            self.scrub_worker.run
        )

        self.scrub_worker.frame_ready.connect(
            self._on_scrub_frame
        )

        self.scrub_thread.start()

        #
        # Playback decoder: sequential decode-ahead on its own thread + fetcher,
        # feeding a small frame queue the UI pulls from during playback.  This
        # keeps playback decode off the UI thread (so audio can't starve it)
        # while still showing every frame in order (unlike the latest-wins
        # scrub worker).
        #

        self.playback_thread = QThread(self)

        self.playback_worker = PlaybackWorker(
            self.current_filename,
            self.index,
        )

        self.playback_worker.moveToThread(
            self.playback_thread
        )

        self.playback_thread.started.connect(
            self.playback_worker.run
        )

        self.playback_thread.start()

        #
        # Thumbnail strip decoder (own thread + fetcher).  Keeps the ~9-frame
        # strip decode off the UI thread, which is the main cause of HD
        # navigation freezing.
        #

        self.thumb_thread = QThread(self)

        self.thumb_worker = ThumbnailWorker(
            self.current_filename,
            self.index,
        )

        self.thumb_worker.moveToThread(
            self.thumb_thread
        )

        self.thumb_thread.started.connect(
            self.thumb_worker.run
        )

        self.thumb_worker.thumb_ready.connect(
            self._on_thumb_ready
        )

        self.thumb_thread.start()

    def _on_thumb_ready(self, frame_index, width, image, letter=""):
        # Deliver a decoded thumbnail to the bar (on the UI thread).
        if not self.frames:
            return
        self.thumbnail_bar.set_thumb_image(frame_index, width, image, letter)

    def _on_scrub_frame(
            self,
            frame_index,
            image,
            letter="",
    ):
        #
        # Show whatever the worker decoded.  During a drag this "chases" the
        # cursor - on SD it keeps up frame-for-frame; on HD the preview flips
        # through frames as fast as they decode rather than only on pause.
        #

        if not self.frames:
            return

        # A frame decoded for an earlier position.  During a drag it is shown
        # - the preview chasing the cursor is the point of a scrub.  At any
        # other time it is dropped: the comment here always said so, over a
        # bare `pass`, so a cold jump followed at once by an arrow key showed
        # the jump's frame AFTER the step had shown the right one - the
        # picture one frame behind the timecode, with nothing to put it right
        # (code scan, 2026-11-13; reproduced four times in four).
        if frame_index != self.current_frame and not getattr(
                self, "_scrubbing", False):
            return

        self._set_preview_frame_type(letter)
        self.preview.setPixmap(
            QPixmap.fromImage(image)
        )

        # Keep the centre (cursor) thumbnail in step with the preview on cold
        # jumps too, by reusing this decoded image (scaled down).  Guarantees
        # the green centre thumbnail matches the preview rather than going
        # blank while the async strip catches up.
        if frame_index == self.current_frame:
            self.thumbnail_bar.set_center_from_image(
                frame_index, image, letter
            )

    def _on_index_failed(
            self,
            message,
    ):
        self.index_builder = None

        self.index_progress.hide()

        self.statusBar().showMessage(
            self.tr("Could not open video: %s") % message
        )

    def _reset_media_state(self):
        """Clear all per-file state when opening a new (or no) video."""

        # A reference frame belongs to the recording it came from.
        if getattr(self, "_reference_panel", None) is not None:
            self._reference_panel.discard()
            self._reference_panel = None

        #
        # Cancel an in-flight index build.
        #

        if self.index_builder is not None:
            self.index_builder.cancel()
            self.index_builder.wait()
            self.index_builder = None

        #
        # Stop the background scrub decoder and its thread.
        #

        if self.scrub_worker is not None:
            self.scrub_worker.stop()

        if self.scrub_thread is not None:
            self.scrub_thread.quit()
            self.scrub_thread.wait()
            self.scrub_thread = None

        self.scrub_worker = None

        if self.playback_worker is not None:
            self.playback_worker.stop()

        if self.playback_thread is not None:
            self.playback_thread.quit()
            self.playback_thread.wait()
            self.playback_thread = None

        self.playback_worker = None

        if self.thumb_worker is not None:
            self.thumb_worker.stop()

        if self.thumb_thread is not None:
            self.thumb_thread.quit()
            self.thumb_thread.wait()
            self.thumb_thread = None

        self.thumb_worker = None

        #
        # Release the previous fetcher's decoder/container.
        #

        if self.fetcher is not None:
            self.fetcher.close()
            self.fetcher = None

        self.container = None

        self.index = None

        self.frames = []
        self.current_frame = 0
        self.selected_scene = None

        self._saved_ranges = []

        self.setWindowTitle(
            VERSION_STRING
        )

        #
        # Stop any transport.
        #

        self.playing = False
        self.transport_direction = 0
        self.transport_started = False
        self.transport_timer.stop()

        #
        # Clear cuts, pending IN/OUT, undo/redo and scene markers.
        #

        self.selection = SelectionManager()
        self.scenes = SceneManager()

        #
        # Thumbnail pixmaps are keyed by frame index, which means something
        # different in a new file - drop them.
        #

        if hasattr(self, "thumbnail_bar"):
            self.thumbnail_bar.clear_cache()
            # Stops a sound waveform still being worked out for the old file.
            self.thumbnail_bar.waveform.reset()

    def update_timecode(self):

        # Every frame change clears the status bar, which wiped a message
        # meant to be read - "Loaded N chapter mark(s)" vanished as the first
        # frame was drawn.  A message that asks to be held keeps its time.
        if time.monotonic() < getattr(self, "_status_hold_until", 0.0):
            return
        self.statusBar().clearMessage()

    def _playback_interval(self):
        """The playback tick, in ms: a quarter of a frame, so a frame is
        shown within a few ms of its time."""
        fps = self.fps if getattr(self, "fps", 0) else DEFAULT_FPS
        return max(4, round(1000 / fps / 4))

    def transport_step(self):

        if not self.isActiveWindow():
            return

        #
        # Playback
        #

        if self.playing:

            #
            # While the user is dragging the timeline, let the scrub drive the
            # playhead.  Don't advance from the (now stale) wall-clock anchor,
            # or playback fights the drag and snaps back to the old position on
            # release.  Keep the anchor cleared so playback re-anchors at the
            # released frame once the drag ends.
            #
            if self._scrubbing:
                self._play_anchor_time = None
                return

            last = len(self.frames) - 1

            #
            # Play on a smooth wall clock (this is what made playback smooth
            # before audio existed) and let the background worker skip ahead if
            # it falls behind.  The picture is correct real-time; audio is
            # aligned to it by seeking the SOUND to the right spot (see
            # _update_audio / _audio_offset), not by shifting the picture.
            #

            # The clock starts when the SOUND does, not when Play was
            # pressed: the picture holds its first frame until the output
            # reports sound playing, and counts from when that began.  It
            # used to start at once, so the picture ran ahead by however
            # long the sound took - filmed at about 320 ms against mpv.
            # Called on every tick: see playing_for().
            #
            heard = 0.0
            if self._audio_active:
                heard = self.audio.playing_for()

            if self._play_anchor_time is None:
                if heard is None:
                    return
                self._play_anchor_time = time.perf_counter() - heard
                self._play_anchor_frame = self.current_frame
                self._anchor_follows_sound = bool(
                    self._audio_active
                    and getattr(self.audio, "true_position", False))
            elif (getattr(self, "_anchor_follows_sound", False)
                    and self._audio_active and heard):
                # The sound server's position for the sound being heard
                # settles over the first fraction of a second of a Play (by
                # 15-80 ms, measured at the sound card, 2026-12-10), and the
                # sound card's clock and the PC's drift apart slowly over a
                # long Play.  Ease the picture's clock towards it, at most
                # a millisecond a tick - too little to see - rather than
                # trusting the first reading for the whole Play.  Only for
                # a position that moves smoothly (the direct output): Qt's
                # figure moves in steps of the server's block size, and
                # chasing it would make the picture wobble.
                drift = (time.perf_counter() - heard) - self._play_anchor_time
                if abs(drift) > 0.040:
                    # More than a frame out - sound that joined late after a
                    # jump, typically on a Blu-ray that is slow to decode:
                    # snap the picture to the sound at once rather than
                    # easing over a second or more (on request).
                    self._play_anchor_time += drift
                elif abs(drift) > 0.002:
                    self._play_anchor_time += max(-0.001, min(0.001, drift))

            elapsed = (
                time.perf_counter()
                - self._play_anchor_time
            )

            target = (
                self._play_anchor_frame
                + int(elapsed * self.fps)
            )

            snapped = False

            # "Play across join": hop over the removed part, then stop a few
            # seconds in.  The playback anchor moves with the hop, so the
            # wall clock carries on from the far side.  Decided on the frame
            # that will actually be shown.
            join_play = getattr(self, "_join_play", None)
            if target <= self.current_frame:
                # Not yet time for the next frame: the timer ticks several
                # times a frame (_playback_interval).  It used to tick once
                # a frame and show the next frame on every tick, so each
                # frame appeared on the first tick after its time - up to a
                # whole frame (40 ms) late, by an amount fixed for the Play
                # by where the timer happened to start.  Measured at the
                # sound card (2026-12-10), that was what was left of the
                # sync's Play-to-Play spread once the sound's own position
                # was known.
                return
            join_hopped = False
            if join_play is not None:
                if not join_play["jumped"] and target > join_play["jump_at"]:
                    join_play["jumped"] = True
                    target = join_play["jump_to"]
                    # The sound restarts on the far side (_resync_audio),
                    # and its position with it: stop following the old one.
                    self._anchor_follows_sound = False
                    self._play_anchor_time = time.perf_counter()
                    self._play_anchor_frame = target
                    snapped = True
                    join_hopped = True
                elif join_play["jumped"] and target >= join_play["stop_at"]:
                    self.current_frame = join_play["stop_at"]
                    self.playing = False
                    self._play_anchor_time = None
                    self.transport_timer.stop()
                    self.transport_controls.update_buttons()
                    self.update_display()
                    return

            if target >= last:
                self.current_frame = last

                self.playing = False
                self._play_anchor_time = None

                self.transport_timer.stop()

                self.transport_controls.update_buttons()

                self.update_display()

                return

            #
            # Advance to the target frame (skips frames if we fell behind, so
            # playback tracks real time rather than drifting slow).
            #


            self.current_frame = target
            if join_hopped:
                # Bring the sound across the gap with the picture.
                self._resync_audio()

            #
            # Display the frame the background worker decoded for us - the UI
            # thread never decodes during playback.  On a discontinuity (drift
            # correction) tell the worker to jump.  If nothing is ready yet,
            # hold the last frame rather than block.
            #
            worker = self.playback_worker
            if worker is not None:
                if snapped:
                    worker.seek(target)

                data = worker.take(target)
                if data is not None:
                    self._set_preview_frame_type(
                        data[2] if len(data) > 2 else ""
                    )
                    self.preview.setPixmap(
                        QPixmap.fromImage(data[1])
                    )

                self.update_timecode()
                self.transport_panel.update_transport()
                self.scene_bar.update()
            else:
                self.update_preview_only()

            return

        #
        # Held arrow-key transport
        #

        if not self.transport_direction:
            return

        #
        # first repeat delay
        #

        if not self.transport_started:
            self.transport_started = True

            self.transport_timer.setInterval(
                33
            )

            return

        self.current_frame = max(
            0,
            min(
                len(self.frames) - 1,
                self.current_frame
                +
                self.transport_direction
            )
        )

        self.step_display()

    def step_display(self):
        """Display update for frame-stepping: preview AND thumbnail strip both
        synchronous, so the strip the user is watching stays exactly in sync.

        Stepping is sequential, so both decodes hit the fetcher's cheap
        fast-path; doing them inline keeps everything in lockstep without the
        async lag/frame-dropping that made the strip unreliable.
        """
        if not self.frames:
            return

        frame = self.frames[self.current_frame]
        if frame is not None:
            self._set_preview_frame_type(
                frame_label(frame, self.fetcher, self.current_frame)
            )
            self.preview.setPixmap(
                render_frame(
                    frame,
                    self.container,
                    self.preview.width(),
                    self.preview.height(),
                )
            )

        self.thumbnail_bar.refresh_sync()

        self.update_timecode()
        self.transport_panel.update_transport()
        self.transport_controls.update_buttons()
        self.scene_bar.update()

    def update_preview_only(self):

        if not self.frames:
            return

        frame = (
            self.frames[
                self.current_frame
            ]
        )

        if frame is not None:
            self._set_preview_frame_type(
                frame_label(frame, self.fetcher, self.current_frame)
            )
            self.preview.setPixmap(

                render_frame(
                    frame,
                    self.container,
                    self.preview.width(),
                    self.preview.height(),
                    fast=True,
                )

            )

        self.update_timecode()

        self.transport_panel.update_transport()

        self.scene_bar.update()

    def update_display(self):

        if not self.frames:
            return

        #
        # Preview frame.  A sequential step (or a cached frame) is cheap, so
        # decode it synchronously for instant, judder-free feedback.  Only a
        # cold jump (an uncached, non-sequential target - ~200ms on HD) is
        # handed to the background worker so the UI doesn't freeze.
        #

        cheap = (
            self.fetcher is not None
            and self.fetcher.can_serve_cheaply(self.current_frame)
        )

        if cheap:
            frame = self.frames[self.current_frame]
            if frame is not None:
                self._set_preview_frame_type(
                frame_label(frame, self.fetcher, self.current_frame)
            )
                self.preview.setPixmap(
                    render_frame(
                        frame,
                        self.container,
                        self.preview.width(),
                        self.preview.height(),
                    )
                )
                # Set the centre thumbnail from the same frame so it always
                # matches the preview (the async strip fill can't guarantee
                # this on its own).
                self.thumbnail_bar.set_center_from_frame(
                    self.current_frame, frame, self.container
                )
        elif self.scrub_worker is not None:
            self.scrub_worker.request(
                self.current_frame,
                self.preview.width(),
                self.preview.height(),
            )

        self.draw_thumbnails()

        self.update_timecode()

        self.scene_bar.update()

        self.transport_panel.update_transport()

        self.transport_controls.update_buttons()

        self.info_panel.update_info()

        if hasattr(
                self,
                "scene_list",
        ):

            try:
                self.scene_list.refresh()

            except Exception as e:
                print(
                    e
                )

    def goto_frame(self, frame_index):
        """Jump the cursor to a specific frame and refresh the display.

        Used by clickable thumbnails (and any other 'jump straight here'
        navigation).  Stops playback first so the view settles on the chosen
        frame rather than continuing from it.
        """
        if not self.frames:
            return

        last = len(self.frames) - 1
        self.current_frame = max(0, min(frame_index, last))

        # Settle on the chosen frame rather than playing on from it.
        self.playing = False
        self.transport_direction = 0
        self.transport_started = False
        self.transport_timer.stop()

        self.update_display()
        self.setFocus()

    # Seconds played either side of a join by "Play across join".
    JOIN_PLAY_SECONDS = 3

    def join_span(self, row):
        """(start, last_before, first_after, stop) frames for the join at a
        scene-list row, or None where there is no join.

        The join is the one the Info panel's Splice line shows: at the row's
        start, between the last frame kept before it and the first frame kept
        at or after it - in Scene Mode the scene before running into this
        one, in Cut Mode the programme either side of this cut.  The span runs
        a few seconds into each side, kept within the kept ranges so nothing
        removed is ever played.
        """
        scene_list = getattr(self, "scene_list", None)
        if scene_list is None or not self.frames:
            return None
        rows = scene_list.displayed_ranges()
        if not 0 <= row < len(rows):
            return None
        row_start = rows[row][0]
        kept = sorted(self.selection.ranges)
        before = [(s, min(e, row_start - 1)) for s, e in kept if s < row_start]
        after = [(max(s, row_start), e) for s, e in kept if e >= row_start]
        if not before or not after:
            return None
        out_start, last_before = before[-1]
        first_after, in_end = after[0]
        lead = max(1, round(self.JOIN_PLAY_SECONDS * (self.fps or 25.0)))
        return (max(out_start, last_before - lead + 1), last_before,
                first_after, min(in_end, first_after + lead - 1))

    def play_across_join(self, row=None):
        """Play the original from a few seconds before a join to a few seconds
        after it, skipping what is removed (optional; Settings > General).

        Shows whether the programme carries on at the right frame without
        saving.  It plays the source, not the saved result: the frames at the
        join are the ones the save keeps, which is what is being checked.
        """
        if not self.frames:
            return
        if row is None:
            row = self.selected_scene
        span = self.join_span(row) if row is not None else None
        if span is None:
            self.statusBar().showMessage(
                self.tr("Select a scene or cut that has a join to play "
                        "across."), 5000)
            self._status_hold_until = time.monotonic() + 5.0
            return
        start, last_before, first_after, stop = span
        self.goto_frame(start)              # also stops any playback
        self.transport_controls.toggle_play()
        if not self.playing:
            return
        self._join_play = {"jump_at": last_before, "jump_to": first_after,
                           "stop_at": stop, "jumped": False}
        self.statusBar().showMessage(self.tr("Playing across join"), 7000)
        self._status_hold_until = time.monotonic() + 7.0

    def scrub_to(
            self,
            frame_index,
    ):
        """Move to a frame during a scrub: cheap UI now, preview decoded async.

        No thumbnail decode and no UI-thread frame decode - the preview is
        served by the background worker so dragging stays responsive on HD.
        """
        if not self.frames:
            return

        starting = not self._scrubbing
        self._scrubbing = True
        self.current_frame = frame_index

        # A drag started during playback silences the sound until the mouse
        # is let go (see _update_audio); the picture follows the drag.
        if starting and self.playing:
            self._update_audio()

        #
        # Instant, decode-free feedback.
        #

        self.update_timecode()
        self.scene_bar.update()
        self.transport_panel.update_transport()

        #
        # Ask the worker for the preview frame (latest-wins, off the UI thread).
        #

        if self.scrub_worker is not None:
            self.scrub_worker.request(
                frame_index,
                self.preview.width(),
                self.preview.height(),
            )

    def scrub_finish(self):
        """End of a scrub: lock in the exact frame and refresh everything."""
        if not self.frames:
            return

        self._scrubbing = False

        #
        # If the seek happened mid-playback, re-anchor the video clock at the
        # new position and start the sound again from here: it was silenced
        # for the drag (_update_audio), and if it is still running for any
        # reason it is moved to the new place rather than left where it was.
        #
        if self.playing:
            self._play_anchor_time = None
            if self._audio_active:
                self._resync_audio()
            else:
                self._update_audio()
            if self.playback_worker is not None:
                self.playback_worker.seek(self.current_frame)

        self.update_display()

    def jump_frames(
            self,
            frames,
    ):

        #
        # fps is a float from the source, so callers like fps*30 produce a
        # float; array indices must be ints, so coerce here.
        #

        frames = int(frames)

        if not self.frames:
            return

        #
        # Stop playback
        #

        self.playing = False

        self.transport_timer.stop()

        self.transport_direction = 0

        self.transport_started = False

        self.current_frame = max(
            0,
            min(
                len(self.frames) - 1,
                self.current_frame + frames
            )
        )

        self.update_display()

    def _wheel_scrub(self, frames):
        """Move the playhead by `frames`, as the wheel asks.

        Stops playback first, the same as any other deliberate navigation.
        Single-frame moves go through step_display(), which keeps the preview
        and the thumbnail strip in lockstep - the same path the arrow keys use.
        Bigger jumps use the normal display update.
        """
        if not self.frames:
            return
        frames = int(frames)
        if not frames:
            return

        self.playing = False
        self.transport_timer.stop()
        self.transport_direction = 0
        self.transport_started = False

        target = max(0, min(len(self.frames) - 1, self.current_frame + frames))
        if target == self.current_frame:
            return
        self.current_frame = target

        if abs(frames) == 1:
            self.step_display()
        else:
            self.update_display()

    def wheelEvent(self, event):
        """Scrub with the mouse wheel: a notch per frame, Ctrl for a bigger
        jump.

        Only reached for widgets that don't want the wheel themselves.  The
        preview is a QLabel and the thumbnail strip a plain QWidget, so both
        let the event through to here; the scene list and the volume slider
        consume it and keep scrolling and adjusting volume respectively.  That
        division is Qt's own event propagation rather than anything special, so
        it stays correct as the interface changes.
        """
        if not self.frames:
            super().wheelEvent(event)
            return

        delta = event.angleDelta().y()
        if not delta:
            # Horizontal-only (tilt) wheels have nothing to say about time.
            super().wheelEvent(event)
            return

        # Reversing direction starts a fresh count, so a jitter in one
        # direction can't cancel out a deliberate turn in the other.
        if (delta > 0) != (self._wheel_accum > 0):
            self._wheel_accum = 0

        # A conventional wheel reports 120 units per notch; trackpads and
        # high-resolution wheels send much smaller amounts, so accumulate and
        # act once a full notch's worth has arrived.  Without this, a trackpad
        # would either do nothing or fly off down the timeline.
        self._wheel_accum += delta
        notches = int(self._wheel_accum / 120)
        if notches:
            self._wheel_accum -= notches * 120
            if event.modifiers() & Qt.ControlModifier:
                step = max(1, int(self.fps * self.jump_seconds("small")))
            else:
                step = 1
            # Wheel away from you moves forward through the recording.
            self._wheel_scrub(notches * step)

        event.accept()

    def _report_config_migration(self):
        """Tell the user if their settings were copied from the old folder.

        Shown once, on the first run after the rename - the migration only
        happens once, so this only fires once.  A message box rather than a
        status line: settings moving house is worth a moment's attention, and
        the status bar is easy to miss.
        """
        from config.loader import MIGRATION_NOTE, take_config_problem
        problem = take_config_problem()
        if problem:
            kept = problem.get("kept") or ""
            message = self.tr(
                "Your settings file could not be read, so Snipwright has "
                "started with the default settings.\n\n%s") % (
                problem.get("error") or "")
            if kept:
                message += "\n\n" + self.tr(
                    "The file was kept as:\n%s\n\nCorrect it, or copy "
                    "your settings across from it, then restart.") % kept
            QMessageBox.warning(self, self.tr("Settings"), message)
        if not MIGRATION_NOTE:
            return
        log.info(MIGRATION_NOTE)
        if MIGRATION_NOTE.startswith("Couldn't"):
            QMessageBox.warning(self, self.tr("Settings"), MIGRATION_NOTE)
        else:
            self.statusBar().showMessage(
                self.tr("Settings brought across from your previous "
                        "installation."), 10000)
            QMessageBox.information(
                self, self.tr("Settings moved"), MIGRATION_NOTE)

    def commit_selection(self):
        """Save the pending IN/OUT as a kept (green) range."""
        sel = self.selection
        # Say why nothing happened, rather than appearing to ignore the click.
        # The markers deliberately survive a commit, so after adding a scene
        # the OUT is still sitting at that scene's end - mark IN for the next
        # scene, forget the OUT, and the span runs backwards. commit_range()
        # refuses it; without a message the button looks broken.
        if (sel.pending_in is not None and sel.pending_out is not None
                and sel.pending_in > sel.pending_out
                and len(sel._marked_since_commit) < 2):
            self.statusBar().showMessage(
                self.tr("Mark OUT for this scene - the OUT marker is still on "
                        "the previous one."), 6000)
            return
        if sel.pending_in is None or sel.pending_out is None:
            self.statusBar().showMessage(
                self.tr("Mark IN and OUT first, then add the scene."), 4000)
            return
        if not self._confirm_edge_paired_add():
            return
        if self.selection.commit_range():
            self.scene_list.refresh()

            self.update_timecode()

            self.scene_bar.update()

            self.draw_thumbnails()

            self.info_panel.update_info()

    def _confirm_edge_paired_add(self):
        """Ask before a scene running to an edge replaces scenes.

        Mark In and Mark Out pair with the far edge of the recording, as in
        VideoReDo.  Mark In for the next scene, forget Mark Out, press Add,
        and the scene runs to the END - and in Scene Mode an overlapping Add
        replaces what it overlaps, so every later scene goes without a word.
        A user once lost two scenes to a leftover marker; the guard against
        that is now this question.  Asked only when the far marker came from
        the pairing AND something would be replaced; "Don't ask again" turns
        it off, and Settings > General turns it back on.
        """
        sel = self.selection
        settings = self.config.setdefault("settings", {})
        if not settings.get("confirm_edge_scene", True):
            return True
        if not sel.edge_paired():
            return True
        n = sel.scenes_overlapped()
        if n == 0:
            return True
        to_end = "out" in sel._edge_paired
        if sel._edge_paired >= {"in", "out"}:
            text = self.tr("This scene is the whole recording, because Mark In "
                           "and Mark Out have not been used yet.")
        elif to_end:
            text = self.tr("This scene runs to the end of the recording, "
                           "because Mark Out has not been used since Mark In.")
        else:
            text = self.tr("This scene runs from the start of the recording, "
                           "because Mark In has not been used since Mark Out.")
        if n == 1:
            text += "\n\n" + self.tr("Adding it will replace a scene you have "
                                     "already marked.")
        else:
            text += "\n\n" + self.tr("Adding it will replace %1 scenes you "
                                     "have already marked.").replace("%1", str(n))
        box = QMessageBox(self)
        box.setWindowTitle(self.tr("Add Selection"))
        box.setIcon(QMessageBox.Question)
        box.setText(text)
        add_btn = box.addButton(self.tr("Add Scene"), QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(add_btn)
        dont_ask = QCheckBox(self.tr("Don't ask again"))
        box.setCheckBox(dont_ask)
        box.exec()
        if box.clickedButton() is not add_btn:
            return False
        if dont_ask.isChecked():
            settings["confirm_edge_scene"] = False
            save_config(self.config)
        return True

    def _after_selection_change(self):
        """Refresh everything that reflects the cut list."""
        self.scene_list.refresh()
        self.update_timecode()
        self.scene_bar.update()
        self.draw_thumbnails()
        self.info_panel.update_info()

    def cut_selection(self):
        """Cut Mode: remove the marked IN/OUT from what's being kept.

        A cut landing inside a kept scene splits it in two, which is what lets
        you work through a programme taking out one advert break at a time.
        If the mark begins inside a cut you've already made, that cut is
        replaced rather than extended - the same way re-marking a scene in
        Scene Mode corrects it, so a cut that's a few frames out can simply be
        re-marked instead of deleted and redone.
        """
        sel = self.selection

        if sel.pending_in is None or sel.pending_out is None:
            self.statusBar().showMessage(
                self.tr("Mark IN and OUT first, then cut."), 4000)
            return

        # The same leftover-marker trap Scene Mode was given a guard for.
        #
        # The markers survive a cut on purpose, so a boundary that is a frame
        # out can be nudged and re-cut.  But that leaves the OUT sitting on
        # the cut just made: mark IN for the next one, forget the OUT, press
        # Cut, and the span runs BACKWARDS from the old OUT to the new IN.
        # min/max below would quietly turn that into the gap between them and
        # cut material the user never marked.
        #
        # Only when a single fresh marker is involved, so marking OUT then IN
        # deliberately still works and so does nudging - see commit_range().
        # This was fixed for Scene Mode in 2.7.4 and NOT here, which left the
        # trap in the mode most people use for adverts.
        if (sel.pending_in > sel.pending_out
                and len(sel._marked_since_commit) < 2):
            self.statusBar().showMessage(
                self.tr("Mark OUT for this cut - the OUT marker is still on "
                        "the previous one."), 6000)
            return

        start = min(sel.pending_in, sel.pending_out)
        end = max(sel.pending_in, sel.pending_out)

        changed = False

        if self.frames:
            # Decide by OVERLAP, not by where the IN marker happens to land.
            #
            # This used to ask only whether the new IN fell inside an existing
            # cut.  If it did, that cut was replaced and both ends moved; if it
            # did not, the span was subtracted instead - and subtracting can
            # only ever REMOVE material, so it could pull a cut's start earlier
            # but never pull its end back.
            #
            # A user reported the result: adjusting both ends of a cut in one
            # operation moved the IN and left the OUT alone, and pressing Cut a
            # second time without touching anything then fixed it - because by
            # then the IN was inside the cut and the other path ran.  It needed
            # all three of: both markers moved before pressing, the new IN
            # outside the cut, and the new OUT inside it. Miss any one and it
            # behaved, which is why it went unnoticed for so long.
            #
            # Scene Mode has always replaced - see the EDIT-vs-ADD rule in
            # commit_range() - so this also makes the two modes agree: what you
            # marked is what you get.
            overlapping = [
                (c_start, c_end)
                for c_start, c_end in sel.cut_ranges(len(self.frames) - 1)
                if min(c_end, end) >= max(c_start, start)
            ]
            if overlapping:
                changed = sel.replace_cuts(overlapping, start, end)
            else:
                changed = sel.subtract_range(start, end)
        else:
            changed = sel.subtract_range(start, end)

        if changed:
            self._after_selection_change()

    def trim_unselected(self):
        """Keep only the marked IN/OUT, cutting everything outside it.

        The usual way to top-and-tail a recording in one action.
        """
        sel = self.selection

        if sel.pending_in is None or sel.pending_out is None:
            self.statusBar().showMessage(
                self.tr("Mark IN and OUT first, then trim."), 4000)
            return

        start = min(sel.pending_in, sel.pending_out)
        end = max(sel.pending_in, sel.pending_out)
        if self.frames:
            # The marked span is what is KEPT.  Cuts lying inside it stay
            # cut (cut the adverts, then top-and-tail), but when the marks
            # ARE a cut - picked from the list, as clicking one does - or
            # sit inside one, keeping only what was already kept there
            # leaves nothing, and the whole recording went (reported
            # 2026-10-15): then the span itself is kept, the rest cut.
            cuts = sel.cut_ranges(len(self.frames) - 1)
            inside = any(c_start <= start and end <= c_end
                         for c_start, c_end in cuts)
            if inside:
                if sel.ranges != [(start, end)]:
                    sel.push_undo_state()
                    sel.ranges = [(start, end)]
                    sel.clear_pending()
                    self._after_selection_change()
                return
        if sel.intersect_range(start, end):
            self._after_selection_change()

    def select_all(self):
        """Keep the whole programme - Cut Mode's starting state, and a way to
        begin again from everything in either mode."""
        if not self.frames:
            return

        if self.selection.select_all(len(self.frames) - 1):
            self._after_selection_change()

    def add_unselected(self):
        """Scene Mode: everything OUTSIDE the marked IN/OUT becomes the
        scenes - VideoReDo's Add Unselected.

        From the start of the recording to just before IN, and from just
        after OUT to the end; the marked part ends up unselected whatever
        it was before.  One undo step.  This used to invert every scene instead, which is what
        VideoReDo's separate Invert does - that is invert_selection() now.
        """
        if not self.frames:
            return
        if self._edit_mode() == "cut":
            # Cut Mode's counterpart, as the button beside Cut Selection is.
            self.trim_unselected()
            return
        sel = self.selection
        if sel.pending_in is None or sel.pending_out is None:
            self.statusBar().showMessage(
                self.tr("Mark IN and OUT first, then add what is outside "
                        "them."), 4000)
            self._status_hold_until = time.monotonic() + 4.0
            return
        start = min(sel.pending_in, sel.pending_out)
        end = max(sel.pending_in, sel.pending_out)
        last = len(self.frames) - 1
        spans = []
        if start > 0:
            spans.append((0, start - 1))
        if end < last:
            spans.append((end + 1, last))
        # The scenes BECOME everything outside the marks - the marked part
        # unselected, the rest selected.  Merging the outside into the
        # existing scenes instead kept a scene picked from the list, so the
        # whole recording ended up selected (reported 2026-10-15).
        if sel.ranges == spans:
            return
        pin, pout = sel.pending_in, sel.pending_out
        sel.push_undo_state()
        sel.ranges = spans
        # The marks stay, as after a committed scene (see commit_selection).
        sel.pending_in, sel.pending_out = pin, pout
        self._after_selection_change()

    def invert_selection(self):
        """Swap what is kept for what is not - VideoReDo's Invert All Cuts.

        The gaps between the current kept ranges (and the head and tail of
        the recording) become the kept ranges; in Scene Mode the scenes
        become the adverts between them.  With nothing kept, it keeps the
        whole recording.  One undo step.
        """
        if not self.frames:
            return

        total = len(self.frames)
        ranges = sorted(self.selection.ranges)

        inverted = []
        cursor = 0
        for start, end in ranges:
            if start > cursor:
                inverted.append((cursor, start - 1))
            cursor = max(cursor, end + 1)
        if cursor <= total - 1:
            inverted.append((cursor, total - 1))

        self.selection.push_undo_state()
        self.selection.ranges = inverted
        self.selection.clear_pending()
        self._after_selection_change()

    def clear_all_scenes(self):
        """Start again in one undoable step (VideoReDo's Clear All).

        What "start again" means depends on the mode: in Scene Mode it clears
        every scene, leaving nothing selected; in Cut Mode it removes every cut,
        putting the whole programme back.  Either way it also clears any pending
        IN/OUT, and does nothing - leaving the undo history alone - when there
        is nothing to clear.
        """
        if self._edit_mode() == "cut" and self.frames:
            last = len(self.frames) - 1

            if self.selection.ranges == [(0, last)] and \
                    self.selection.pending_in is None and \
                    self.selection.pending_out is None:
                return      # already whole - nothing to undo back to

            self.selection.select_all(last)
            self._after_selection_change()
            return

        if (
                not self.selection.ranges
                and self.selection.pending_in is None
                and self.selection.pending_out is None
        ):
            return

        self.selection.push_undo_state()

        self.selection.clear_all()

        self.scene_list.refresh()

        self.update_timecode()

        self.scene_bar.update()

        self.draw_thumbnails()

        self.info_panel.update_info()

    def goto_selection_start(self):
        """S: step to the nearest scene START to the left of the playhead.

        Pressing S repeatedly walks back through the scene starts one at a time
        and, like F5/F6, wraps past the first scene round to the last.  This is
        independent of which scene is highlighted in the list - it always works
        from where the playhead currently is.
        """
        if not self.frames or not self.selection.ranges:
            return

        starts = sorted(r[0] for r in self.selection.ranges)
        earlier = [s for s in starts if s < self.current_frame]
        target = earlier[-1] if earlier else starts[-1]   # wrap to last

        self.current_frame = max(0, min(target, len(self.frames) - 1))
        self.update_display()

    def goto_selection_end(self):
        """E: step to the nearest scene END to the right of the playhead.

        Pressing E repeatedly walks forward through the scene ends one at a time
        and wraps past the last scene round to the first.
        """
        if not self.frames or not self.selection.ranges:
            return

        ends = sorted(r[1] for r in self.selection.ranges)
        later = [e for e in ends if e > self.current_frame]
        target = later[0] if later else ends[0]           # wrap to first

        self.current_frame = max(0, min(target, len(self.frames) - 1))
        self.update_display()

    def mark_in(self):

        # Whether this becomes a new scene or replaces/edits an existing one is
        # decided at commit time by whether the IN..OUT span overlaps an
        # existing scene (see SelectionManager.commit_range).  Here the IN is
        # placed, pairing OUT with the end as VideoReDo does.
        if not self.frames:
            return
        self.selection.mark_in(
            self.current_frame, len(self.frames) - 1
        )

        self.update_timecode()

        self.scene_bar.update()

        self.transport_panel.update_transport()

        self.transport_controls.update_buttons()

        # The Info panel's Selection row reads the markers, so it has to be
        # told about a mark - without this it sat empty until a scene was
        # added and clicked.
        self.info_panel.update_info()

    def mark_out(self):

        if not self.frames:
            return
        self.selection.mark_out(
            self.current_frame
        )

        self.update_timecode()

        self.scene_bar.update()

        self.transport_panel.update_transport()

        self.transport_controls.update_buttons()

        self.info_panel.update_info()

    def draw_thumbnails(self):
        self.thumbnail_bar.refresh()

    def goto_timecode(self):
        if not self.frames:
            return

        from ui.goto_dialog import GoToTimecodeDialog

        dialog = GoToTimecodeDialog(
            self.current_frame,
            len(self.frames) - 1,
            self,
        )

        accepted = (
            dialog.exec() == QDialog.Accepted
        )

        # Always pull focus back to the main window so the navigation keys
        # keep working whether the dialog was accepted or cancelled.
        self.setFocus()

        if (
                accepted
                and
                dialog.frame is not None
        ):
            self.current_frame = dialog.frame

            #
            # Stop any playback so the jump lands cleanly (mirrors what
            # double-clicking a scene does).
            #

            self.playing = False

            self.transport_direction = 0

            self.transport_started = False

            self.transport_timer.stop()

            self.transport_panel.update_transport()

            self.update_display()

    def clear_scene_selection(self):
        """Drop the scene-list highlight, leaving the IN/OUT markers alone.

        Called when the playhead is moved somewhere else - clicking the
        timeline, say.  The yellow highlight says "this is the row you are
        working on", so it should not survive navigating away from it.  The
        markers are a different thing: they hold the edit in progress, and
        VideoReDo leaves those where they are too.
        """
        has_rows = bool(
            self.scene_list.selectionModel().selectedRows()
        )

        if self.selected_scene is None and not has_rows:
            return

        self.selected_scene = None

        self.scene_list.clearSelection()

        self.info_panel.update_info()

        self.scene_bar.update()

    def select_scene_row(
            self,
            row,
            load_markers=True,
    ):
        """Make `row` of the scene list the current selection.

        The single path for selecting a row, whether by click, double-click or
        Up/Down, so all three behave the same.

        Ranges come from the scene list itself, not from `selection.ranges`:
        Cut Mode lists the cuts, so row N there is *not* kept range N, and
        reading the kept ranges directly sent the playhead, the Info panel and
        the IN/OUT markers to the wrong span entirely.

        Loading the row into the IN/OUT markers mirrors VideoReDo, and is what
        makes a scene editable - the span then overlaps the existing scene, so
        committing adjusts that scene rather than adding another (see
        SelectionManager.commit_range).
        """
        ranges = self.scene_list.displayed_ranges()

        if row < 0 or row >= len(ranges):
            return

        self.selected_scene = row

        start, end = ranges[row]

        if load_markers:
            self.selection.set_in(start)
            self.selection.set_out(end)

        # Move the playhead into the selected row so S/E act on it.
        if self.frames:
            self.current_frame = max(
                0,
                min(start, len(self.frames) - 1),
            )

        self.update_timecode()

        self.info_panel.update_info()

        self.scene_bar.update()

        self.transport_panel.update_transport()

        self.transport_controls.update_buttons()

        self.update_display()

        log_verbose(
            log,
            "scene list: row %d selected, span %d-%d, markers now %s/%s",
            row,
            start,
            end,
            self.selection.pending_in,
            self.selection.pending_out,
        )

    def scene_clicked(
            self,
            row,
            column,
    ):

        self.select_scene_row(row)

        # Pull focus back to the main window so the navigation keys work
        # straight away (without first having to click in the video).
        self.setFocus()

    def scene_double_clicked(
            self,
            row,
            column,
    ):

        #
        # Stop playback first: a double-click means "take me to this scene",
        # and leaving the transport running would carry the playhead straight
        # back out of it.
        #

        self.playing = False

        self.transport_direction = 0

        self.transport_started = False

        self.transport_timer.stop()

        # Selecting the row does the rest - playhead, markers, Info panel.
        # Single-click now loads the markers too, so this differs only in
        # stopping the transport.
        self.select_scene_row(row)

        # Pull focus back to the main window so S/E and the other navigation
        # keys work immediately after double-clicking, without needing to click
        # in the video first.
        self.setFocus()

    def _update_remove_button(self):
        """Enable the Remove button only while one or more scenes are selected."""
        if hasattr(self, "remove_scenes_btn"):
            has_selection = bool(
                self.scene_list.selectionModel().selectedRows()
            )
            self.remove_scenes_btn.setEnabled(has_selection)

    def delete_selected_scenes(self):
        """Remove every selected scene from the cut list in a single undo step.

        Falls back to the current row if the model reports no selection (e.g.
        the Delete key with a current-but-unselected row).
        """
        rows = sorted(
            idx.row()
            for idx in self.scene_list.selectionModel().selectedRows()
        )

        if not rows:
            current = self.scene_list.currentRow()
            if current >= 0:
                rows = [current]

        if not rows:
            return

        if self._edit_mode() == "cut":
            # The rows are cuts, so removing one means putting that part of the
            # programme back rather than deleting a kept scene.
            cuts = self.scene_list.displayed_ranges()
            spans = [cuts[r] for r in rows if 0 <= r < len(cuts)]
            removed = self.selection.union_ranges(spans)
        else:
            removed = self.selection.remove_ranges(rows)

        if not removed:
            return

        self.selected_scene = None
        self.scene_list.clearSelection()

        self.scene_list.refresh()
        self.scene_bar.update()
        self.update_timecode()
        self.info_panel.update_info()

    # Held-down jump keys repeat no faster than this.  The keyboard repeats
    # around 25-30 times a second, which would cover two hours of programme in
    # a few seconds of a long jump with no chance to see where it was going.
    JUMP_REPEAT_MS = 100

    _JUMP_ACTIONS = (
        ("jump_back_10", "small", -1),
        ("jump_forward_10", "small", 1),
        ("jump_back_30", "medium", -1),
        ("jump_forward_30", "medium", 1),
        ("jump_back_120", "large", -1),
        ("jump_forward_120", "large", 1),
    )

    def _keyframe_frames(self):
        """Frame numbers of the recording's keyframes (I-frames), sorted.

        From the frame index's keyframe timestamps, worked out once per
        opened recording.
        """
        index = getattr(self, "index", None)
        if index is None:
            return []
        cached = getattr(self, "_keyframe_cache", None)
        if cached is not None and cached[0] is index:
            return cached[1]
        frames = sorted({index.index_of_pts(p)
                         for p in getattr(index, "keyframe_pts", []) or []})
        self._keyframe_cache = (index, frames)
        return frames

    def jump_to_iframe(self, direction):
        """Move to the previous (-1) or next (+1) I-frame.

        For finding your way the way Avidemux users are used to; a cut does
        not need to be on one - Snipwright cuts on any frame.
        """
        if not self.frames:
            return
        keyframes = self._keyframe_frames()
        if not keyframes:
            return
        if direction > 0:
            i = bisect.bisect_right(keyframes, self.current_frame)
            if i >= len(keyframes):
                return
        else:
            i = bisect.bisect_left(keyframes, self.current_frame) - 1
            if i < 0:
                return
        self.jump_frames(keyframes[i] - self.current_frame)

    _IFRAME_ACTIONS = (("jump_previous_iframe", -1), ("jump_next_iframe", 1))

    def _repeat_jump(self, event):
        """Carry on jumping while a jump key (Shift/Ctrl + arrow) is held.

        Auto-repeated key presses are otherwise ignored - a held arrow scrubs
        through the transport timer instead - so holding a jump key used to
        move once and then stop, or only now and again.  Returns True if the
        event was a jump key, whether or not this repeat moved the playhead.
        """
        if not self.frames:
            return False
        for action, sign in self._IFRAME_ACTIONS:
            if self.keys.match(event, action):
                now = _startup_clock.monotonic()
                last = getattr(self, "_last_repeat_jump", 0.0)
                if (now - last) * 1000 >= self.JUMP_REPEAT_MS:
                    self._last_repeat_jump = now
                    self.jump_to_iframe(sign)
                return True
        for action, size, sign in self._JUMP_ACTIONS:
            if self.keys.match(event, action):
                now = _startup_clock.monotonic()
                last = getattr(self, "_last_repeat_jump", 0.0)
                if (now - last) * 1000 >= self.JUMP_REPEAT_MS:
                    self._last_repeat_jump = now
                    self.jump_frames(sign * self.fps * self.jump_seconds(size))
                return True
        return False

    def keyPressEvent(
            self,
            event,
    ):

        if event.isAutoRepeat():
            self._repeat_jump(event)
            return

        #
        # File / project shortcuts.  These are handled before the "no video
        # loaded" guard below so that Open Video / Import Project work from an
        # empty window; the ones that act on a loaded video are guarded.
        #

        if self.keys.match(event, "full_screen"):
            self.toggle_full_screen()
            return

        if self.keys.match(event, "thumbnails_zoom_out"):
            self.zoom_thumbnails(+1)
            return

        if self.keys.match(event, "thumbnails_zoom_in"):
            self.zoom_thumbnails(-1)
            return

        if self.keys.match(event, "capture_frame"):
            self.capture_frame()
            return

        if self.keys.match(event, "set_reference_frame"):
            self.set_reference_frame()
            return

        # Unassigned by default; only does anything with the setting on.
        if self.keys.match(event, "play_across_join"):
            if self.config.get("settings", {}).get("play_across_join", False):
                self.play_across_join()
            return

        if self.keys.match(event, "open_video"):
            self.open_video()
            return

        if self.keys.match(event, "open_project"):
            self.open_project()
            return

        if self.keys.match(event, "save_video"):
            if self.frames:
                self.export_video()
            return

        if self.keys.match(event, "save_project"):
            if self.frames:
                self.save_project()
            return

        if self.keys.match(event, "save_project_as"):
            if self.frames:
                self.save_project_as()
            return

        if self.keys.match(event, "queue_to_batch"):
            if self.frames:
                self.queue_to_batch()
            return

        if self.keys.match(event, "close_video"):
            if self.frames:
                self.close_video()
            return

        if not self.frames:
            return

        if self.keys.match(event, "goto_timecode"):
            self.goto_timecode()
            return

        if self.keys.match(event, "show_program_info"):
            self.show_program_info()
            return

        if self.keys.match(event, "detect_commercials"):
            self.detect_commercials()
            return

        if (
                self.playing
                and
                not self.keys.match(
                    event,
                    "play_pause",
                )
        ):
            self.playing = False

            self.transport_timer.stop()

        #
        # Stop transport when pressing
        # non-navigation keys
        #

        if event.key() not in (
                Qt.Key_Left,
                Qt.Key_Right,
        ):
            self.transport_timer.stop()

            self.transport_direction = 0

            self.transport_started = False

        delta = 0

        if self.keys.match(
                event,
                "play_pause",
        ):

            self.playing = (
                not
                self.playing
            )

            if self.playing:

                self._play_anchor_time = None

                self.transport_timer.setInterval(self._playback_interval())

                self.transport_timer.start()

                self.transport_controls.update_buttons()

            else:

                self._play_anchor_time = None

                self.transport_timer.stop()

                self.transport_controls.update_buttons()

                #
                # Bring the strip / scene bar up to the paused frame.
                #

                self.update_display()

            return

        if self.keys.match(
                event,
                "scene_toggle",
        ):
            self.scenes.toggle(
                self.current_frame
            )

            self.update_display()

            return

        if self.keys.match(
                event,
                "scene_previous",
        ):
            self.current_frame = (

                self.scenes
                .previous(
                    self.current_frame
                )

            )

            self.update_display()

            return

        if self.keys.match(
                event,
                "scene_next",
        ):
            self.current_frame = (

                self.scenes
                .next(
                    self.current_frame
                )

            )

            self.update_display()

            return

        if self.keys.match(
                event,
                "undo",
        ):

            if self.selection.undo():
                self.scene_list.refresh()

                self.scene_bar.update()

                self.info_panel.update_info()

            return

        if self.keys.match(
                event,
                "redo",
        ):

            if self.selection.redo():
                self.scene_list.refresh()

                self.scene_bar.update()

                self.info_panel.update_info()

            return

        if self.keys.match(
                event,
                "mark_in",
        ):
            self.mark_in()

            return

        if self.keys.match(
                event,
                "mark_out",
        ):
            self.mark_out()

            return

        if self.keys.match(
                event,
                "commit_selection",
        ):

            self.commit_selection()

            return

        if self.keys.match(
                event,
                "add_unselected",
        ):

            self.add_unselected()

            return

        if self.keys.match(
                event,
                "cut_selection",
        ):

            self.cut_selection()

            return

        if self.keys.match(
                event,
                "trim_unselected",
        ):

            self.trim_unselected()

            return

        if self.keys.match(event, "invert_selection"):
            self.invert_selection()
            return

        if self.keys.match(
                event,
                "select_all",
        ):

            self.select_all()

            return

        if self.keys.match(
                event,
                "clear_all_scenes",
        ):

            self.clear_all_scenes()

            return

        if self.keys.match(
                event,
                "goto_selection_start",
        ):

            self.goto_selection_start()

            return

        if self.keys.match(
                event,
                "goto_selection_end",
        ):

            self.goto_selection_end()

            return

        if self.keys.match(
                event,
                "clear_selection",
        ):

            #
            # Delete selected saved range
            #

            if (
                    self.scene_list.selectionModel().selectedRows()
                    or self.selected_scene is not None
            ):
                # Delete EVERY highlighted scene, not just the last-clicked one
                # (the button already used this plural path; the key didn't).
                self.delete_selected_scenes()

                return

            #
            # Otherwise clear pending IN/OUT
            #

            self.selection.clear_pending()

            self.scene_bar.update()

            self.update_timecode()

            self.info_panel.update_info()

            return

        if self.keys.match(
                event,
                "jump_start",
        ):
            self.current_frame = 0

            self.update_display()

            return

        if self.keys.match(
                event,
                "jump_end",
        ):
            self.current_frame = max(
                0,
                len(self.frames) - 1
            )

            self.update_display()

            return

        if self.keys.match(event, "jump_previous_iframe"):
            self.jump_to_iframe(-1)
            return

        if self.keys.match(event, "jump_next_iframe"):
            self.jump_to_iframe(1)
            return

        if self.keys.match(
                event,
                "jump_back_10",
        ):
            self.jump_frames(
                -(self.fps * self.jump_seconds("small"))
            )

            return

        if self.keys.match(
                event,
                "jump_forward_10",
        ):
            self.jump_frames(
                self.fps * self.jump_seconds("small")
            )

            return

        if self.keys.match(
                event,
                "jump_back_30",
        ):
            self.jump_frames(
                -(self.fps * self.jump_seconds("medium"))
            )

            return

        if self.keys.match(
                event,
                "jump_forward_30",
        ):
            self.jump_frames(
                self.fps * self.jump_seconds("medium")
            )

            return

        if self.keys.match(
                event,
                "jump_back_120",
        ):
            self.jump_frames(
                -(self.fps * self.jump_seconds("large"))
            )

            return

        if self.keys.match(
                event,
                "jump_forward_120",
        ):
            self.jump_frames(
                self.fps * self.jump_seconds("large")
            )

            return

        if self.keys.match(
                event,
                "frame_right",
        ):
            delta = 1

        if self.keys.match(

                event,

                "frame_left",

        ):
            delta = -1

        if not delta:
            return

        #
        # Immediate single frame move
        #

        self.current_frame = max(
            0,
            min(
                len(self.frames) - 1,
                self.current_frame + delta
            )
        )

        self.step_display()

        #
        # Prepare continuous motion
        #

        self.transport_direction = delta

        self.transport_started = False

        self.transport_timer.setInterval(
            250
        )

        self.transport_timer.start()

    def _preview_clicked(
            self,
            event,
    ):
        #
        # Toggle play/pause on a left click in the preview (only when a
        # video is loaded).
        #

        if self.frames:
            self.transport_controls.toggle_play()

    def resizeEvent(
            self,
            event,
    ):
        super().resizeEvent(event)

        #
        # Re-render the current frame to the new preview size.  The frame is
        # served from the fetcher cache, so this is just a rescale, no decode.
        #

        if self.frames:
            self.update_preview_only()

            #
            # If the window is resized or maximised *during* playback, tell the
            # background decoder the new preview size too.  Otherwise it keeps
            # emitting frames at the old size and the video only catches up when
            # playback next pauses.
            #

            worker = getattr(self, "playback_worker", None)
            if worker is not None:
                worker.set_size(
                    self.preview.width(),
                    self.preview.height(),
                )

    def closeEvent(
            self,
            event,
    ):
        # Warn before quitting with unsaved scene edits.
        if self.frames and not self._confirm_discard_changes(self.tr("Quit")):
            event.ignore()
            return

        # A background batch can't survive the app closing - warn, then stop it.
        controller = getattr(self, "batch_controller", None)
        if controller is not None and controller.is_running():
            choice = QMessageBox.question(
                self,
                self.tr("Batch running"),
                self.tr("A batch is still running. Quitting will stop it after the "
                "current job.\n\nQuit anyway?"),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if choice != QMessageBox.Yes:
                event.ignore()
                return
            controller.stop()
            controller.wait(10000)

        # An export handed to the Batch Manager runs under its own worker,
        # which the batch's stop() doesn't touch.  Until exports could be sent
        # to the background this was covered by accident - the progress dialog
        # was modal, so Quit couldn't be reached while one was running.
        if controller is not None and controller.has_external_running():
            choice = QMessageBox.question(
                self,
                self.tr("Export running"),
                self.tr("An export is still being written in the background. "
                "Quitting will stop it, and the part-finished file will be "
                "discarded.\n\nQuit anyway?"),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if choice != QMessageBox.Yes:
                event.ignore()
                return
            controller.cancel_external(10000)

        # Logo learning is discardable, so it is stopped without asking: it
        # teaches Chalkline something useful but nothing depends on it, and
        # the recordings can always be saved again.  Stopped rather than left
        # running, or Qt destroys a live QThread on the way out.
        #
        # It is now SAID rather than done silently.  Discarding work the user
        # cannot see is one thing; the status bar has been showing "Learning
        # ..." for minutes, and possibly "(3 waiting)" as well, so vanishing
        # without a word would look like the work had completed.  Still not a
        # prompt - the user asked to close, and a question about a background
        # task they never started would be an obstacle - just a line in the
        # log and a note they will see if they go looking.
        learner = getattr(self, "_learn_worker", None)
        if learner is not None and learner.isRunning():
            waiting = len(getattr(self, "_learn_queue", []))
            if waiting:
                log.info("Closing while Chalkline was learning; that pass and "
                         "%d queued after it were discarded. Saving those "
                         "projects again will teach it the same lessons.",
                         waiting)
            else:
                log.info("Closing while Chalkline was learning; that pass was "
                         "discarded. Saving the project again will teach it "
                         "the same lesson.")
            self._learn_queue = []
            learner.cancel()
            learner.wait(5000)

        # Detection and Quick Stream Fix run on threads of their own; quitting
        # under them destroyed a running QThread on the way out.  Their
        # results belong to a recording being closed, so they are stopped.
        for attr in ("_detect_worker", "_open_qsf_worker",
                     "_streamfix_worker", "_export_fix_worker"):
            job = getattr(self, attr, None)
            try:
                if job is not None and job.isRunning():
                    job.cancel()
                    job.wait(5000)
            except Exception:
                pass

        # The sound waveform's ffmpeg pass, likewise.
        try:
            self.thumbnail_bar.waveform.shutdown()
        except Exception:
            pass

        # Remember the window size for next launch (use the normal, non-
        # maximised geometry so a maximised session doesn't save a giant size),
        # plus whether it was maximised so we can restore that state.
        try:
            maximized = self.isMaximized()
            # Closed while full screen: remember what it was before, not
            # full screen itself, which the next launch does not restore.
            if self.isFullScreen():
                maximized = getattr(self, "_maximised_before_full_screen",
                                    False)
            geo = self.normalGeometry()
            self.config.setdefault("window", {})
            if geo.width() > 0 and geo.height() > 0:
                self.config["window"]["width"] = geo.width()
                self.config["window"]["height"] = geo.height()
            self.config["window"]["maximized"] = maximized
            save_config(self.config)
        except Exception:
            pass

        # If a restart was requested (e.g. after a language change), launch a
        # fresh instance now that the close has been confirmed and the settings
        # saved.  startDetached spawns it independently; this instance then
        # finishes closing and quits.
        if getattr(self, "_restart_after_close", False):
            try:
                import os
                from PySide6.QtCore import QProcess
                script = os.path.abspath(sys.argv[0])
                QProcess.startDetached(sys.executable, [script] + sys.argv[1:])
            except Exception:
                pass

        #
        # Stop the background scrub thread before the window is destroyed,
        # otherwise Qt warns/crashes about a running QThread.
        #

        self._reset_media_state()

        # The editor has let go of its file, the batch has stopped and
        # learning was discarded above: working copies saved from go now.
        try:
            self._tidy_saved_copies(editor_closed=True)
        except Exception:
            log.debug("Working-copy tidy on close failed", exc_info=True)

        super().closeEvent(event)

    def keyReleaseEvent(
            self,
            event,
    ):

        if event.isAutoRepeat():
            return

        if event.key() in (
                Qt.Key_Left,
                Qt.Key_Right,
        ):
            self.transport_timer.stop()

            self.transport_direction = 0

            self.transport_started = False

            self.update_display()


class _SlowTooltipStyle(QProxyStyle):
    """Lengthens the tooltip wake-up delay so hover hints appear after a short
    pause rather than almost immediately, and gives check/radio indicators a
    visible outline on the Light theme.  Everything else is delegated to the
    wrapped base style, so the app's look is otherwise unchanged."""

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.SH_ToolTip_WakeUpDelay:
            return 1200    # milliseconds
        return super().styleHint(hint, option, widget, returnData)

    def drawPrimitive(self, element, option, painter, widget=None):
        super().drawPrimitive(element, option, painter, widget)
        # On the forced Light theme (Fusion), the check/radio indicator's border
        # is a very faint grey derived from the window colour, so the box can be
        # almost invisible against a light background.  Overlay a darker outline
        # so it's clearly visible.  Dark and System themes read fine and are
        # left untouched.
        if element in (QStyle.PrimitiveElement.PE_IndicatorCheckBox,
                       QStyle.PrimitiveElement.PE_IndicatorRadioButton):
            from PySide6.QtGui import QColor, QPen, QPalette, QPainter
            from PySide6.QtCore import Qt
            base = self.baseStyle()
            fusion = (base is not None
                      and base.metaObject().className() == "QFusionStyle")
            if fusion and option.palette.color(
                    QPalette.Window).lightness() > 140:
                painter.save()
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(QColor(90, 90, 90), 1))
                rect = option.rect.adjusted(0, 0, -1, -1)
                if element == QStyle.PrimitiveElement.PE_IndicatorRadioButton:
                    painter.setRenderHint(QPainter.Antialiasing, True)
                    painter.drawEllipse(rect)
                else:
                    painter.drawRoundedRect(rect, 2, 2)
                painter.restore()


_STARTUP_LIBRARIES = _startup_clock.perf_counter()

# Identify the application to the desktop environment so a launched window
# groups under the pinned launcher (snipwright.desktop) rather than appearing as a
# second panel icon.  setDesktopFileName drives the Wayland app_id and the X11
# WM_CLASS the panel matches against StartupWMClass in the .desktop file.
#
# Set BEFORE the QApplication exists: Qt registers with the desktop portal as
# the application is created, and registering before the names were set and
# again after logged "Failed to register with host portal ... Connection
# already associated with an application ID" on every start.
QApplication.setApplicationName("snipwright")
# Deliberately no setApplicationDisplayName: the desktop appends it to the
# window title, which already starts with "Snipwright <version>", giving a
# redundant "... - Snipwright".  The window title carries the name itself.
QApplication.setDesktopFileName("snipwright")

app = QApplication(
    sys.argv
)

# Application icon (window + taskbar).  Set on the QApplication so every
# top-level window and dialog inherits it.
try:
    from utils.icons import app_icon
    app.setWindowIcon(app_icon())
except Exception:
    pass

# Set up logging as early as we can, so anything that goes wrong from here on
# leaves a trace in the per-day log file.  Reads the log folder / retention
# straight from the config on disk.
try:
    from utils.applog import configure_logging

    _boot_cfg = ensure_config()
    _log_file = configure_logging(
        _boot_cfg.get("paths", {}).get("log_folder", ""),
        _boot_cfg.get("settings", {}).get("log_max_age_days", 30),
        _boot_cfg.get("settings", {}).get("verbose_logging", False),
        max_files=_boot_cfg.get("settings", {}).get("log_max_files", 30),
    )
    log.info("Starting %s", VERSION_STRING)
    from utils.startdir import moved_from as _start_dir_moved
    if _start_dir_moved:
        log.info("Started from a folder that can no longer be reached "
                 "(%s: %s); working from %s instead.",
                 _start_dir_moved[0], _start_dir_moved[1], os.getcwd())
    if _log_file is not None:
        log.info("Logging to %s", _log_file)

    # Say so plainly: without this, a log with no playback or scene-selection
    # lines is ambiguous between "verbose was off" and "those things did not
    # happen", which cost a round trip to work out.
    log.info(
        "Verbose logging: %s",
        "on" if _boot_cfg.get("settings", {}).get("verbose_logging", False)
        else "off (Settings -> Logs to turn it on)",
    )
except Exception:
    # Never let a logging problem stop the app launching.
    pass

# Appearance: apply the user's chosen theme (System / Light / Dark).  This sets
# the palette, the Fusion style for Light/Dark (or the desktop's own for
# System), and a readable tooltip style - wrapped in the slow-tooltip proxy so
# hints still appear after a brief pause rather than instantly.
try:
    from ui.theme import apply_theme

    _theme_mode = _boot_cfg.get("settings", {}).get("theme", "system")
    apply_theme(app, _theme_mode, wrap_style=_SlowTooltipStyle)
except Exception:
    # If theming fails for any reason, fall back to the plain readable tooltip
    # so the app still launches looking sensible.
    app.setStyleSheet(
        "QToolTip { color:#f0f0f0; background-color:#2b2b2b;"
        " border:1px solid #555; padding:4px 6px; }"
        " #infoBox { border: 1px solid #555555; }"
    )

# Language: install the chosen UI translation before any windows are built, so
# every translatable string picks it up.  English is the built-in default and
# needs no file; an unknown or missing language quietly falls back to English.
try:
    from ui.i18n import install_language

    _lang = _boot_cfg.get("settings", {}).get("language", "en")
    install_language(app, _lang)
except Exception:
    pass

class _TooltipGate(QObject):
    """Eats the hover hints in the editor window, and only there.

    It used to be an app-wide filter that swallowed EVERY tooltip - so
    turning off the hints on the play and step buttons also hid the ones that
    carry information nothing else shows: what each remembered logo has
    scored, a long path abbreviated in a menu, a queue row's error. The user
    turned it off for the transport buttons, went looking for a logo's record
    in the Remembered Logos dialog, and found nothing there to see.

    It was then narrowed to the transport panel alone, which left the play
    and skip row, the action buttons and the Charms bar still hinting with
    the setting off.  Asked for (2026-11-13): it covers the editor window -
    every widget whose window is the main window.  Dialogs and menus are
    their own windows, so their informative tooltips still show.  The volume
    control is let through: its only tooltip says why it is disabled (no Qt
    Multimedia), which is information, not a hint.
    """

    def __init__(self, window):
        super().__init__()
        self._window = window

    def eventFilter(self, obj, event):
        if event.type() != QEvent.ToolTip:
            return False
        if self._window is None or not isinstance(obj, QWidget):
            return False
        from ui.transport_panel import VolumeControl
        try:
            # QWidget.window(obj), not obj.window(): several of the editor's
            # panels keep the main window in an attribute called "window",
            # which hides Qt's method - calling it raised "'MainWindow'
            # object is not callable" each time one of them was hovered.
            if QWidget.window(obj) is not self._window:
                return False
            widget = obj
            while widget is not None:
                if isinstance(widget, VolumeControl):
                    return False
                widget = widget.parentWidget()
            return True    # swallow it
        except RuntimeError:
            # The window has been destroyed; let it through.
            return False


# Only one editor at a time.
#
# Two copies share the batch queue, the settings file, the logo store and the
# staging folder, and two Batch Managers running at once will both work through
# the same queue with nothing marking a job as taken - measured, they exported
# the same recordings to the same paths five seconds apart.  See HANDOVER.md
# item 1h.
#
# Done BEFORE the window is built, so a second launch costs almost nothing and
# never flashes a window it is about to close.  If the lock is held, the file
# we were asked to open is handed to the copy already running and this process
# exits - the second process exists because the user double-clicked a project,
# so simply refusing to start would leave that project unopened.
_instance = None
try:
    from watch.single_instance import EditorInstance

    _instance = EditorInstance()
    if not _instance.acquire():
        _args = [a for a in sys.argv[1:] if not a.startswith("-")]
        _wanted = _args[0] if _args else ""
        # The desktop's activation token for this launch (Wayland), handed
        # over so the running copy can use it - see _bring_to_front().
        _token = os.environ.get("XDG_ACTIVATION_TOKEN") or None
        # The running copy may still be starting - it answers only once its
        # window exists - so give it a few seconds rather than opening a
        # second window straight away.
        _outcome = _instance.hand_off_when_ready(_wanted, token=_token,
                                                 wait=10.0)
        if _outcome == "handed":
            log.info("Snipwright is already running - handed over %s%s",
                     _wanted or "(no file)",
                     " with the launch's activation token" if _token else "")
            sys.exit(0)
        if _outcome == "acquired":
            # The other copy closed before it answered; this one now holds
            # the lock and carries on as the only copy.
            log.info("The other Snipwright closed while this one waited; "
                     "starting normally.")
        else:
            # The lock was held but nothing answered in ten seconds: a
            # half-dead instance.  Better to start than to leave the user
            # with an editor that will not open.
            log.warning("Snipwright appears to be running but did not "
                        "respond within 10 seconds; starting anyway.")
            _instance = None
except SystemExit:
    raise
except Exception:
    log.debug("Single-instance check unavailable", exc_info=True)
    _instance = None


window = MainWindow()

# Respect the "Show tooltips" setting.  The window owns the filter so the
# setting can be toggled later without a restart.
try:
    window._apply_tooltip_setting()
except Exception:
    pass

window.show()


def _log_startup_time():
    """How long start-up took, once the window is actually on screen.

    Runs from the event loop's first pass, after the window has been shown.
    "Loading libraries" is from the first line of this file to the end of its
    imports; "building the window" is the rest.  Whether this Python is a
    virtualenv is logged with it, so installs can be compared from the logs.
    """
    now = _startup_clock.perf_counter()
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    log.info(
        "Start-up took %.1fs to the window (loading libraries %.1fs, "
        "building the window %.1fs); Python %s from %s (%s)",
        now - _STARTUP_T0, _STARTUP_LIBRARIES - _STARTUP_T0,
        now - _STARTUP_LIBRARIES, sys.version.split()[0], sys.executable,
        "virtualenv" if in_venv else "system-wide")


QTimer.singleShot(0, _log_startup_time)

# Open a file passed on the command line (e.g. "Open with Snipwright" from the
# file manager, which the .desktop entry forwards via %f).  A video opens in
# the editor; a .vprj/.edl project loads its video and cuts.  Anything we don't
# recognise is ignored - the app just opens empty.  Done after show() so the
# window exists to receive it and any error dialog has a parent.
def _bring_to_front(token=None):
    """Come forward when another launch hands a file over.

    A window manager normally REFUSES to let a background application take
    focus - that request needs a recent user-interaction timestamp, and the
    process that had one (the second launch, started from the file manager)
    has already exited by the time we get here.  The refusal is correct
    behaviour for an application being rude, and this is the one case where it
    is not: the user double-clicked a project, so they plainly want it.
    Without this the project loads invisibly and double-clicking looks like it
    did nothing.  A save prompt appears anyway, because a modal dialog is
    allowed through - which is why the effect is only noticed when nothing
    needed saving.

    So ask properly and accept the answer.  Un-minimise first, or raising a
    minimised window achieves nothing.  `alert()` asks the desktop to draw
    attention to the window - a flashing taskbar button on Windows, an urgency
    hint on KDE and GNOME.

    ON CINNAMON NONE OF IT WORKS: the window stays where it is and the panel
    entry does not flash either.  That is accepted rather than fought.  The
    project still loads; only the focus does not follow.  Forcing it means
    toggling always-on-top or similar, which flickers, is exactly what
    focus-stealing prevention exists to stop, and is unreliable anyway.

    These calls stay because they are harmless where refused and DO work on
    other desktops.

    On Wayland the second launch now hands over its activation token
    (XDG_ACTIVATION_TOKEN), and it is used here, so the raise carries the
    user's own click instead of being asked for unprompted.  It also ends
    the launch for the desktop: GNOME showed a busy pointer for 15 seconds
    after a second start, waiting for a token nothing used (issue #14).
    Qt's Wayland plugin activates with XDG_ACTIVATION_TOKEN from the
    environment when one is set, and clears it once used - so it is put
    there, just before the window asks to be activated.  X11's
    DESKTOP_STARTUP_ID is not handled: Qt offers no way to hand it to a
    window from Python.
    """
    if token:
        try:
            if QApplication.platformName() == "wayland":
                os.environ["XDG_ACTIVATION_TOKEN"] = token
                log.info("Using the launch's activation token to come forward.")
        except Exception:
            log.debug("Could not set the activation token", exc_info=True)
    try:
        if window.isMinimized():
            window.showNormal()
        window.show()
        window.raise_()
        window.activateWindow()
        # Refused on some desktops (Cinnamon ignores it); honoured on others.
        app.alert(window, 0)
    except Exception:
        log.debug("Could not bring the window forward", exc_info=True)


def _open_launch_argument(path=None):
    """Open a file given on the command line, or handed over by a second launch.

    `path` is None for the normal startup case, where it comes from argv.  A
    second copy of Snipwright passes the file it was asked to open and then
    exits; this is what actually opens it.

    The same function serves both deliberately.  It already routes `.vprj`,
    `.edl` and video extensions correctly, and `load_project_file()` already
    raises the window and asks before discarding unsaved edits - with a Cancel
    that leaves the current project alone.  Re-implementing any of that on the
    receiving side would be two versions of the same decision, free to drift.
    """
    if path is None:
        args = [a for a in sys.argv[1:] if not a.startswith("-")]
        if not args:
            return
        path = args[0]
    if not path:
        # A second launch with no file - the user started Snipwright again.
        # Nothing to open, so just come to the front.
        _bring_to_front()
        return
    if not os.path.isfile(path):
        return
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext in (".vprj", ".swproj"):
            # A project carries its own source video and cuts.
            window.load_project_file(path)
        elif ext == ".edl":
            # An EDL has no video of its own, so this offers to locate one.
            # It used to point at a File -> Import -> EDL menu entry that has
            # never existed.
            window.load_edl_file(path)
        elif ext in MainWindow._DND_EXTS:
            window._open_video_path(path)
        else:
            # Unknown extension: try it as a video rather than refuse outright,
            # since the user explicitly asked us to open it.
            window._open_video_path(path)
    except Exception:
        log.exception("Failed to open launch argument: %s", path)

_open_launch_argument()

# Listen for later launches now the window exists to receive them.  Anything
# handed over arrives on the Qt event loop, so it lands on the GUI thread and
# can open dialogs safely.
if _instance is not None:
    def _handed_over(path, token=None):
        try:
            _bring_to_front(token)
            log.info("Another launch handed over: %s", path or "(no file)")
            _open_launch_argument(path)
        except Exception:
            log.exception("Failed to open a handed-over file: %s", path)

    _instance.listen(_handed_over)
    app.aboutToQuit.connect(_instance.release)

sys.exit(
    app.exec()
)
