"""The main window's Quick Stream Fix commands and its working copies.

Quick Stream Fix: Tools -> Quick Stream Fix (repair the open recording and
reload it, or save a repaired copy elsewhere), the repair offered when a
recording is opened, and the repair-and-reload after a save fails, with the
scenes moved onto the repaired copy.

Working copies: the repaired copies written to the working folder - naming
them, keeping the ones still in use, deleting them once a save from them has
succeeded, and the age-based clear-out.

MainWindow takes these methods on from QuickStreamFixActions, so they work on
the window's own state - self.config, self.current_filename, self.selection,
self.batch_controller and the rest - exactly as when they were written in
main.py.  This module imports nothing from main.py.

Translation: lupdate files these strings under the QuickStreamFixActions
context.  PySide6 looks a translation up under the window's own class first
and then under each class it inherits from, so they are found at run time.
"""

import logging
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QMessageBox, QProgressDialog

from repair.stream_fix import StreamFixWorker
# The "save a video" filter: utils/filters.py, built as the dialog opens so
# that it is in the interface language.
from utils.filters import video_save_filter

# The window's own logger, so these lines read in the log exactly as before.
log = logging.getLogger("snipwright")


class QuickStreamFixActions:
    """Quick Stream Fix and working copies, for MainWindow to inherit."""

    # ---------------------------------------------------------------- #
    # Working copies
    # ---------------------------------------------------------------- #

    def _in_use_paths(self, editor_closed=False):
        """Files that must not be deleted from the temp folder.

        Four things can be holding a working copy: the editor itself, an
        export running in the background, Chalkline learning from a project
        just saved (it decodes the recording, and may be queued behind
        another), and - easily missed - a job waiting in the batch queue,
        whose project file may point at the working copy rather than the
        original recording, because the cut points are in the repaired file's
        timeline.  The queue survives restarts, so this matters at startup
        and not only during a session.

        A finished (DONE) job no longer counts: it never runs again, and
        counting it kept every queued copy until the queue was cleared by
        hand (GitHub #21).  `editor_closed` leaves out the editor's file, for
        the tidy as Snipwright closes.
        """
        keep = []
        cur = getattr(self, "current_filename", "") or ""
        if cur and not editor_closed:
            keep.append(cur)
        if getattr(self, "_learn_worker", None) is not None:
            running = getattr(self, "_learn_current", None)
            if running:
                keep.append(running[0])
        for recording, _project in getattr(self, "_learn_queue", []) or []:
            keep.append(recording)
        controller = getattr(self, "batch_controller", None)
        if controller is not None:
            try:
                keep.extend(controller.pending_sources())
            except Exception:
                # Unsure what the queue needs: protect all of it.
                log.debug("Could not list what the batch needs",
                          exc_info=True)
                try:
                    keep.extend(controller.external_sources())
                    keep.extend(controller.queued_sources())
                except Exception:
                    pass
        return [p for p in keep if p]

    def _note_saved_copy(self, path):
        """Remember that a save was made from `path`, if it is one of our
        working copies and the setting is Delete after a successful save.
        It is deleted by _tidy_saved_copies() once nothing needs it."""
        from utils.qsf_temp import (cleanup_mode, is_our_working_copy,
                                    CLEANUP_AFTER_SAVE)
        try:
            if cleanup_mode(self.config.get("settings", {})) \
                    != CLEANUP_AFTER_SAVE:
                return
            if is_our_working_copy(path):
                from batch.controller import norm_path
                self._qsf_saved.add(norm_path(path))
        except Exception:
            log.debug("Could not note the working copy", exc_info=True)

    def _tidy_saved_copies(self, editor_closed=False):
        """Delete the working copies saves have been made from, unless
        something still needs them (see _in_use_paths).  Those still in use
        stay listed and are tried again at the next chance: when the editor
        opens another file or closes, a batch job finishes, a learning pass
        ends, or the hourly tidy."""
        saved = getattr(self, "_qsf_saved", None)
        if not saved:
            return 0, 0
        from utils.qsf_temp import (cleanup_mode, delete, human_size,
                                    CLEANUP_AFTER_SAVE)
        if cleanup_mode(self.config.get("settings", {})) != CLEANUP_AFTER_SAVE:
            # Changed in Settings since: keep them, as now asked.
            saved.clear()
            return 0, 0
        try:
            keep = self._in_use_paths(editor_closed=editor_closed)
        except Exception:
            log.debug("Could not tell what is in use; keeping working copies",
                      exc_info=True)
            return 0, 0
        gone, freed = delete(sorted(saved), keep=keep)
        for path in list(saved):
            if not os.path.exists(path):
                saved.discard(path)
        if gone:
            log.info("Removed %d working copy/copies saved from, freeing %s.",
                     gone, human_size(freed))
        return gone, freed

    def _on_batch_job_done(self, row, _stats=None):
        """A batch job (or an export handed to the batch) has saved: its
        working copies have done their job."""
        controller = getattr(self, "batch_controller", None)
        if controller is None:
            return
        try:
            from batch.job import DONE
            job = controller.jobs[row]
            if job.status != DONE:
                return
            for path in controller.job_files(job):
                self._note_saved_copy(path)
        except Exception:
            log.debug("Could not note a finished job's working copy",
                      exc_info=True)
            return
        self._tidy_saved_copies()

    def _hourly_tidy(self):
        try:
            self._tidy_saved_copies()
            self._prune_working_copies()
        except Exception:
            log.debug("Hourly working-copy tidy failed", exc_info=True)

    def _prune_working_copies(self):
        """Delete working copies older than the configured age."""
        from utils.qsf_temp import prune_orphans, human_size, sweep_age_days

        # 0 (never) when the setting is Keep until I delete them.
        days = sweep_age_days(self.config.get("settings", {}))
        if days <= 0:
            return 0, 0
        gone, freed = prune_orphans(days, keep=self._in_use_paths())
        if gone:
            log.info(
                "Removed %d Quick Stream Fix working copy/copies older than "
                "%s day(s), freeing %s.", gone, days, human_size(freed)
            )
        # And save or Joiner folders a crash left in the working folder.
        from utils.qsf_temp import prune_save_leftovers
        try:
            dirs, dir_bytes = prune_save_leftovers(days)
        except Exception:
            log.debug("Sweeping old save folders failed", exc_info=True)
            dirs, dir_bytes = 0, 0
        if dirs:
            log.info(
                "Removed %d save or Joiner working folder(s) older than %s "
                "day(s), freeing %s.", dirs, days, human_size(dir_bytes))
        return gone, freed

    def _qsf_temp_path(self, ext):
        """A path named '<original> - QSF<ext>' for an internal QSF working
        copy.  Guards the collisions that matter - it never returns the path of
        the file that's currently open (which a re-QSF would clobber), nor of
        one a background export is still reading.

        The folder comes from qsf_temp.temp_dir(), not tempfile directly, so
        the configured Quick Stream Fix folder is honoured here as well as by
        the cleanup that lists and deletes these files.  Those two must agree
        or the sweep would tidy one folder while the editor filled another.
        """
        from utils.qsf_temp import temp_dir
        from utils.media_ext import writable_extension
        # FFmpeg chooses its muxer from the extension, so a working copy of
        # a .bin recording has to be named .ts or the remux fails.
        ext = writable_extension(ext)
        name = f"{self._original_base()} - QSF{ext}"
        path = os.path.join(temp_dir(), name)

        busy = {
            os.path.abspath(self.current_filename)
            if getattr(self, "current_filename", None) else ""
        }
        controller = getattr(self, "batch_controller", None)
        if controller is not None:
            # An adopted export reads its source for the whole run, so
            # overwriting it half way through would corrupt the output.
            busy |= set(controller.external_sources())
        busy.discard("")

        from batch.controller import norm_path
        if norm_path(path) in {norm_path(p) for p in busy}:
            root, e = os.path.splitext(name)
            n = 2
            while True:
                # temp_dir(), not tempfile.gettempdir(): this branch used the
                # latter, which was both undefined here (tempfile is imported
                # inside other methods, not at module level, so a collision
                # raised NameError) and the wrong folder - it would have put
                # the working copy somewhere the QSF sweep never looks.
                candidate = os.path.join(temp_dir(), f"{root} ({n}){e}")
                if norm_path(candidate) not in {norm_path(p) for p in busy}:
                    self._forget_saved_copy(candidate)
                    return candidate
                n += 1
        self._forget_saved_copy(path)
        return path

    def _forget_saved_copy(self, path):
        """A new working copy is about to be written at `path`: any copy of
        the same name saved from earlier is being replaced by one that has
        not been saved from, so it must not be deleted on that account."""
        from batch.controller import norm_path
        saved = getattr(self, "_qsf_saved", None)
        if saved:
            saved.discard(norm_path(path))

    # ---------------------------------------------------------------- #
    # Quick Stream Fix
    # ---------------------------------------------------------------- #

    def _open_with_qsf(self, filename):
        """Quick Stream Fix the chosen file into /tmp, then load the result."""

        # If this file has already been Quick Stream Fixed, skip the redundant
        # repair silently and just open it - QSF-on-open shouldn't nag.  The
        # "run it again anyway?" prompt is reserved for a *manual* Quick Stream
        # Fix; opening should just work.
        try:
            from repair.qsf_registry import is_qsfd
            already_fixed = is_qsfd(filename)
        except Exception:
            already_fixed = False

        if already_fixed:
            self._load_file(filename)
            return

        ext = os.path.splitext(filename)[1] or ".ts"

        tmp_path = self._qsf_temp_path(ext)
        if not self._room_for_repair(filename, tmp_path):
            return

        progress = QProgressDialog(
            self.tr("Quick Stream Fix on open (remuxing)…"),
            self.tr("Cancel"),
            0,
            100,
            self,
        )
        progress.setWindowTitle(self.tr("Opening"))
        # Blocks the editor while it runs (Cancel still works).  It did not -
        # Qt's progress dialog is not modal unless told - so another recording
        # could be opened mid-job and the result landed on THAT one: a
        # detection's cuts applied to the wrong file (code scan, 2026-11-13).
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)

        worker = StreamFixWorker(filename, tmp_path, self)
        self._open_qsf_worker = worker
        generation = getattr(self, "_load_generation", 0)

        worker.progress.connect(progress.setValue)

        def _done(path):
            progress.close()
            self._open_qsf_worker = None
            self._record_qsf(filename, path)
            if self._still_open(generation, self.tr("Quick Stream Fix")):
                self._load_file(path)

        def _fail(message):
            progress.close()
            self._open_qsf_worker = None
            #
            # If the repair fails, fall back to opening the original so the
            # user isn't blocked.
            #
            QMessageBox.warning(
                self,
                self.tr("Quick Stream Fix on open failed"),
                self.tr("%s\n\nOpening the original file instead.") % message,
            )
            self._load_file(filename)

        worker.finished_ok.connect(_done)
        worker.failed.connect(_fail)
        progress.canceled.connect(worker.cancel)

        worker.start()

    def _qsf_confirm_if_already_fixed(self, path):
        """Return True to proceed with Quick Stream Fix, False to skip it.

        If the file has already been QSF-processed before (recorded in the
        registry) and the user hasn't disabled the warning in Settings, ask for
        confirmation first.  Best-effort: any problem reading the registry just
        lets the repair proceed.
        """
        if self.config.get("settings", {}).get("qsf_no_rewarn", False):
            return True

        try:
            from repair.qsf_registry import is_qsfd
            if not is_qsfd(path):
                return True
        except Exception:
            return True

        reply = QMessageBox.question(
            self,
            self.tr("Already Quick Stream Fixed"),
            self.tr("This file appears to have already been processed by Quick Stream "
            "Fix.\n\nRun Quick Stream Fix on it again anyway?"),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return reply == QMessageBox.Yes

    def _record_qsf(self, source_path, output_path):
        """Record both the source and the produced output as QSF-processed, so
        re-opening either is recognised later.  Best-effort; never raises."""
        try:
            from repair.qsf_registry import mark_qsfd
            if source_path:
                mark_qsfd(source_path)
            if output_path:
                mark_qsfd(output_path)
        except Exception:
            pass

    def quick_stream_fix(self):
        """Manual Quick Stream Fix (Tools -> Quick Stream Fix).

        Offers two modes:
          - Repair & reload: remux the current file to temporary storage and
            reload it now, carrying the current scene markers across (remapped
            onto the repaired file).  This matches the auto-on-open and
            on-save-failure behaviour and is what you want when editing an
            imported project.
          - Repair & save a copy: write a permanently-fixed copy to a location
            you choose, leaving what's currently open untouched.
        """
        if not self.current_filename or self.index is None:
            QMessageBox.information(
                self,
                self.tr("Quick Stream Fix"),
                self.tr("Open a video first."),
            )
            return

        # Ask up front if this file has already been Quick Stream Fixed, so a
        # "no" costs no extra clicks (we don't even show the mode chooser).
        if not self._qsf_confirm_if_already_fixed(self.current_filename):
            return

        box = QMessageBox(self)
        box.setWindowTitle(self.tr("Quick Stream Fix"))
        box.setIcon(QMessageBox.Question)
        box.setText(self.tr("How would you like to run Quick Stream Fix?"))
        box.setInformativeText(
            self.tr("Repair and reload: repair to temporary storage and reload it now, "
            "carrying your current scene markers across (recommended when "
            "editing).\n\n"
            "Repair and save a copy: write a permanently-fixed copy to a "
            "location you choose, without changing what's currently open.")
        )

        reload_btn = box.addButton(self.tr("Repair and reload"), QMessageBox.AcceptRole)
        save_btn = box.addButton(self.tr("Repair and save a copy…"), QMessageBox.ActionRole)
        box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(reload_btn)

        box.exec()
        clicked = box.clickedButton()

        if clicked is reload_btn:
            self._qsf_reload_in_place(check=False)
        elif clicked is save_btn:
            self._qsf_save_copy(check=False)

    def _qsf_reload_in_place(self, check=True):
        """Repair the current file to /tmp, reload it, and remap the current
        scene markers (kept ranges AND navigation markers) onto the repaired
        copy - the same robust remap the on-save-failure path uses.

        Quick Stream Fix renumbers timestamps and may drop a few corrupt frames
        (usually clustered at the very start).  When the frame count drops we
        subtract that constant delta - exact for start-clustered drops; when
        nothing was dropped we fall back to a time-based remap.  Either way the
        user is asked to eyeball the markers before saving.
        """

        source = self.current_filename

        # Skip the repair (with confirmation) if this file is already known to
        # have been Quick Stream Fixed.  The manual chooser checks up front, so
        # it passes check=False to avoid asking twice; the import auto-path uses
        # the default and checks here.
        if check and not self._qsf_confirm_if_already_fixed(source):
            return

        # Capture the current markers two ways (frames + times) so we can remap
        # robustly once the repaired index is ready.
        keep_frames = list(self.selection.ranges)
        keep_times = [
            (self.index.seconds_of(a), self.index.seconds_of(b))
            for (a, b) in keep_frames
        ]
        nav_frames = list(self.scenes.markers)
        nav_times = [self.index.seconds_of(m) for m in nav_frames]
        old_frame_count = self.index.frame_count

        ext = os.path.splitext(source)[1] or ".ts"
        tmp_path = self._qsf_temp_path(ext)
        if not self._room_for_repair(source, tmp_path):
            return

        progress = QProgressDialog(
            self.tr("Repairing stream (remuxing)…"),
            self.tr("Cancel"),
            0,
            100,
            self,
        )
        progress.setWindowTitle(self.tr("Quick Stream Fix"))
        # Blocks the editor while it runs (Cancel still works).  It did not -
        # Qt's progress dialog is not modal unless told - so another recording
        # could be opened mid-job and the result landed on THAT one: a
        # detection's cuts applied to the wrong file (code scan, 2026-11-13).
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)

        worker = StreamFixWorker(source, tmp_path, self)
        self._streamfix_worker = worker
        generation = getattr(self, "_load_generation", 0)

        worker.progress.connect(progress.setValue)

        def _done(path):
            progress.close()
            self._streamfix_worker = None
            self._record_qsf(source, path)
            if not self._still_open(generation, self.tr("Quick Stream Fix")):
                return
            self.statusBar().showMessage(self.tr("Re-indexing repaired stream…"))

            def _after_load(new_index):
                delta = old_frame_count - new_index.frame_count
                last = new_index.frame_count - 1

                def remap_frame(orig_frame, orig_time):
                    if delta > 0:
                        return max(0, min(last, orig_frame - delta))
                    return new_index.index_of_seconds(orig_time)

                # Remap kept ranges.
                remapped_ranges = []
                for (a, b), (ta, tb) in zip(keep_frames, keep_times):
                    fa = remap_frame(a, ta)
                    fb = remap_frame(b, tb)
                    if fb < fa:
                        fa, fb = fb, fa
                    remapped_ranges.append((fa, fb))

                # Remap navigation markers.
                remapped_markers = sorted({
                    remap_frame(m, t)
                    for m, t in zip(nav_frames, nav_times)
                })

                self.selection.ranges = remapped_ranges
                self.scenes.markers = remapped_markers
                self._refresh_scenes_from_selection()

                # Land the cursor on the first kept scene, exactly as the
                # pre-QSF import does (line in import _apply).  Without this the
                # reload leaves the cursor at frame 0, so a vprj-imported file
                # that was QSF'd-and-reloaded didn't jump to the first scene
                # the way a plain import does.
                if remapped_ranges:
                    self.goto_frame(remapped_ranges[0][0])

                if remapped_ranges or remapped_markers:
                    self.statusBar().showMessage(
                        self.tr("Stream repaired and reloaded - check your scene "
                        "markers.")
                    )
                    QMessageBox.information(
                        self,
                        self.tr("Stream repaired"),
                        self.tr("The stream has been repaired and reloaded.\n\n"
                        "Your scene markers have been carried over, but the "
                        "repair can shift them slightly. Please check each "
                        "scene (double-click a scene to jump to its start) and "
                        "adjust if needed."),
                    )
                else:
                    self.statusBar().showMessage(
                        self.tr("Stream repaired and reloaded.")
                    )

            self._pending_after_load = _after_load
            self._load_file(path)

        def _fail(message):
            progress.close()
            self._streamfix_worker = None
            QMessageBox.warning(
                self,
                self.tr("Quick Stream Fix failed"),
                message,
            )

        worker.finished_ok.connect(_done)
        worker.failed.connect(_fail)
        progress.canceled.connect(worker.cancel)

        worker.start()

    def _qsf_save_copy(self, check=True):
        """Repair the current file to a location the user chooses, leaving the
        currently-open file untouched (the original manual-QSF behaviour, for
        making a permanently-fixed copy)."""
        if check and not self._qsf_confirm_if_already_fixed(self.current_filename):
            return

        from utils.media_ext import output_extension
        ext = output_extension(self.current_filename)

        save_dir = os.path.dirname(
            self.original_source or self.current_filename
        )

        suggested = self._dedup_path(
            save_dir,
            f"{self._original_base()} - QSF{ext}",
        )

        out_path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Quick Stream Fix - Save As"),
            suggested,
            video_save_filter(),
        )

        if not out_path:
            return

        from utils.same_file import is_same_file
        if is_same_file(out_path, self.current_filename):
            QMessageBox.warning(
                self, self.tr("Quick Stream Fix"),
                self.tr("%s is the recording being repaired, so the copy "
                        "cannot be saved over it. Choose another name or "
                        "folder.") % os.path.basename(out_path))
            return

        # A repaired copy is a full remux, about the size of the recording.
        from utils.free_space import copy_check
        try:
            src_size = os.path.getsize(self.current_filename)
        except OSError:
            src_size = 0
        if not self._room_to_save(
                copy_check(src_size, out_path, label="Save a Copy"), "copy"):
            return

        progress = QProgressDialog(
            self.tr("Repairing stream (remuxing)…"),
            self.tr("Cancel"),
            0,
            100,
            self,
        )
        progress.setWindowTitle(self.tr("Quick Stream Fix"))
        # Blocks the editor while it runs (Cancel still works).  It did not -
        # Qt's progress dialog is not modal unless told - so another recording
        # could be opened mid-job and the result landed on THAT one: a
        # detection's cuts applied to the wrong file (code scan, 2026-11-13).
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)

        worker = StreamFixWorker(
            self.current_filename,
            out_path,
            self,
        )

        self._streamfix_worker = worker

        worker.progress.connect(progress.setValue)

        def _done(path):
            progress.close()
            self._record_qsf(self.current_filename, path)
            QMessageBox.information(
                self,
                self.tr("Quick Stream Fix complete"),
                self.tr("Saved:\n%s") % path,
            )
            self._streamfix_worker = None

        def _fail(message):
            progress.close()
            QMessageBox.warning(
                self,
                self.tr("Quick Stream Fix failed"),
                message,
            )
            self._streamfix_worker = None

        worker.finished_ok.connect(_done)
        worker.failed.connect(_fail)
        progress.canceled.connect(worker.cancel)

        worker.start()

    def _room_for_repair(self, source, tmp_path):
        """Quick Stream Fix's working copy is a full remux - about the size
        of the recording - written to the working folder, which on Linux is
        often held in memory.  Asked before every repair route."""
        from utils.free_space import copy_check
        try:
            size = os.path.getsize(source)
        except OSError:
            size = 0
        return self._room_to_save(
            copy_check(size, tmp_path, label="Quick Stream Fix"), "repair")

    def _qsf_and_reload(self, out_path, keep_ranges, out_format):
        """Quick Stream Fix the current source into /tmp, then reload the
        repaired copy with the scene markers remapped onto it.

        Quick Stream Fix renumbers the stream's timestamps (and may drop a few
        bad frames), so the original markers' frame numbers would point at
        slightly different content on the repaired file.  We capture each
        boundary as a time now, convert those times back to frame numbers on
        the repaired index after reloading, and present them for the user to
        check before saving - we do not auto-export, since a repair can shift
        boundaries slightly and the user should verify them.
        """

        # Capture each scene boundary three ways so we can remap robustly onto
        # the repaired file:
        #   - as a time (seconds), for a time-based remap, and
        #   - as the original frame number, for a frame-count-delta remap.
        # We also note the original total frame count.  Quick Stream Fix tends
        # to drop a few corrupt frames clustered at the very start; when that's
        # the case the boundaries all shift by a constant (the dropped count),
        # so subtracting that delta lands them exactly.  We still let the user
        # verify before saving, so this is a best-effort starting point.
        keep_times = []
        keep_frames = list(keep_ranges)
        old_frame_count = self.index.frame_count
        for a, b in keep_ranges:
            keep_times.append((
                self.index.seconds_of(a),
                self.index.seconds_of(b),
            ))

        source = self.current_filename
        ext = os.path.splitext(source)[1] or ".ts"
        tmp_path = self._qsf_temp_path(ext)
        if not self._room_for_repair(source, tmp_path):
            return

        progress = QProgressDialog(
            self.tr("Repairing the stream (Quick Stream Fix)…"),
            None,  # no cancel button - this is a short, automatic step
            0,
            100,
            self,
        )
        progress.setWindowTitle(self.tr("Repairing"))
        # Blocks the editor while it runs (Cancel still works).  It did not -
        # Qt's progress dialog is not modal unless told - so another recording
        # could be opened mid-job and the result landed on THAT one: a
        # detection's cuts applied to the wrong file (code scan, 2026-11-13).
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)
        progress.setValue(0)

        worker = StreamFixWorker(source, tmp_path, self)
        self._export_fix_worker = worker
        generation = getattr(self, "_load_generation", 0)

        worker.progress.connect(progress.setValue)

        def _fixed(path):
            progress.close()
            self._export_fix_worker = None
            self._record_qsf(source, path)
            if not self._still_open(generation, self.tr("Quick Stream Fix")):
                return

            self.statusBar().showMessage(self.tr("Re-indexing repaired stream…"))

            # Fully load the repaired file so the whole app (preview, fetcher,
            # index, selection) is consistent.  We remap the scene boundaries
            # onto the repaired index as a best-effort starting point, then
            # STOP and ask the user to verify the markers before saving -
            # rather than silently exporting a guess.  A repair can drop a few
            # frames, so the remapped markers may be slightly off; letting the
            # user eyeball them (and nudge if needed) is safer than auto-saving.

            def _after_load(new_index):
                # Remap each scene boundary onto the repaired file's index.
                #
                # Quick Stream Fix usually drops a few corrupt frames at the
                # very start, shifting every later frame by a constant amount.
                # When the frame count dropped, subtract that delta from the
                # original frame numbers - this lands the markers exactly when
                # the drops are start-clustered (the common case).  When no
                # frames were dropped, fall back to a time-based remap.
                delta = old_frame_count - new_index.frame_count
                last = new_index.frame_count - 1

                remapped = []
                if delta > 0:
                    for (a, b) in keep_frames:
                        fa = max(0, min(last, a - delta))
                        fb = max(0, min(last, b - delta))
                        if fb < fa:
                            fa, fb = fb, fa
                        remapped.append((fa, fb))
                else:
                    for (t_start, t_end) in keep_times:
                        fa = new_index.index_of_seconds(t_start)
                        fb = new_index.index_of_seconds(t_end)
                        if fb < fa:
                            fa, fb = fb, fa
                        remapped.append((fa, fb))

                # Replace the selection with the remapped ranges so the UI,
                # scene list and any later save all agree.
                self.selection.ranges = remapped
                self._refresh_scenes_from_selection()

                # Remember the intended output so the next Save can default to
                # the same destination/format/profile the user already chose.
                self._pending_export = (
                    out_path, out_format,
                    getattr(self, "_pending_profile_name", None),
                )

                self.statusBar().showMessage(
                    self.tr("Stream repaired and reloaded - check your scene markers, "
                    "then Save Video.")
                )

                QMessageBox.information(
                    self,
                    self.tr("Stream repaired"),
                    self.tr("The stream has been repaired and reloaded.\n\n"
                    "Your scene markers have been carried over, but the repair "
                    "can shift them slightly. Please check each scene "
                    "(double-click a scene to jump to its start) and adjust if "
                    "needed, then click Save Video when you're happy."),
                )

            self._pending_after_load = _after_load
            self._load_file(path)

        def _fix_failed(message):
            progress.close()
            self._export_fix_worker = None
            QMessageBox.warning(
                self,
                self.tr("Repair failed"),
                self.tr("The stream could not be repaired automatically:\n\n%s") % message,
            )

        worker.finished_ok.connect(_fixed)
        worker.failed.connect(_fix_failed)
        worker.start()
