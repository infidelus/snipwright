"""The main window's Joiner commands.

Joiner -> Add Current Project To Joiner List, Edit Joiner List, Create Video
From Joiner List and Queue Joiner List to Batch; Send to Batch for a join
already running; Edit selection, which loads an entry back into the editor;
and Open Video with several files chosen, which adds them to the list.

MainWindow takes these methods on from JoinerActions, so they work on the
window's own state - self.joiner_list, self.index, self.selection,
self.batch_controller and the rest - exactly as when they were written in
main.py.  This module imports nothing from main.py.

Translation: lupdate files these strings under the JoinerActions context.
PySide6 looks a translation up under the window's own class first and then
under each class it inherits from, so they are found at run time.
"""

import logging
import os

from PySide6.QtWidgets import QDialog, QMessageBox

# The window's own logger, so these lines read in the log exactly as before.
log = logging.getLogger("snipwright")


class JoinerActions:
    """The Joiner menu's commands, for MainWindow to inherit."""

    def add_current_to_joiner(self):
        """Joiner -> Add Current Project To Joiner List.

        Adds each of the open recording's current scenes as its own joiner
        entry, so scenes can be freely reordered and interleaved with scenes
        from other videos.  No need to save a project first; each scene is
        captured in seconds so the entry is self-contained.
        """
        from project.joiner import JoinerEntry
        from project.vprj import cuts_seconds_from_keeps
        from utils.timecode import frame_to_timecode

        source = self.current_filename
        if not source or self.index is None:
            QMessageBox.information(
                self, self.tr("Joiner"),
                self.tr("Open a recording before adding it to the joiner list."))
            return

        total_frames = self.index.frame_count
        # Kept scenes; an empty selection means "the whole file".
        keep = sorted(self.selection.ranges) or [(0, total_frames - 1)]
        fps = self.fps or 25.0

        # Adding the same source twice is perfectly normal when the selections
        # differ - that's how you interleave scenes from one recording.  But
        # adding the *identical* set of scenes again is nearly always a stray
        # second click, so ask in that case only.  Spans are compared to the
        # millisecond, since they're stored as floating-point seconds.
        def _spans(pairs):
            return sorted(
                (round(self.index.seconds_of(s), 3),
                 round(self.index.seconds_of(e), 3))
                for s, e in pairs
            )

        try:
            new_spans = _spans(keep)
            existing = sorted(
                (round(e.start, 3), round(e.end, 3))
                for e in self.joiner_list.entries
                if e.source == source and not e.is_title
            )
        except Exception:
            new_spans, existing = None, None

        if new_spans and existing and new_spans == existing:
            # Whole sentences for one and for several: the "s" and the
            # "is"/"are" used to be pasted in, in English whatever the
            # language.
            names = {"count": len(new_spans),
                     "name": os.path.basename(source)}
            if len(new_spans) == 1:
                question = self.tr("The same %(count)d scene from "
                                   "\"%(name)s\" is already in the joiner "
                                   "list.\n\nAdd again?") % names
            else:
                question = self.tr("The same %(count)d scenes from "
                                   "\"%(name)s\" are already in the joiner "
                                   "list.\n\nAdd again?") % names
            answer = QMessageBox.question(
                self, self.tr("Joiner"), question,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                self.statusBar().showMessage(
                    self.tr("Already in the joiner list: %s")
                    % os.path.basename(source), 6000)
                return

        for start_f, end_f in keep:
            # Per-scene cut list (everything except this one scene), captured
            # frame-accurately so a .vprj can be rebuilt for edit/render.
            cuts, total_duration = cuts_seconds_from_keeps(
                [(start_f, end_f)], self.index)
            # Size this scene from the index's per-frame byte totals, so a
            # scene that runs above the file's average bitrate is not
            # under-reported in the joiner list.
            scene_mb = (
                self.index.estimated_mb(
                    [(start_f, end_f)],
                    self.source_size_bytes,
                )
                if total_frames else 0.0
            )
            self.joiner_list.add(JoinerEntry(
                kind=JoinerEntry.KIND_SCENE,
                source=source,
                description="%s - %s" % (
                    frame_to_timecode(start_f), frame_to_timecode(end_f)),
                start=self.index.seconds_of(start_f),
                end=self.index.seconds_of(end_f),
                cuts=cuts,
                total_duration=total_duration,
                fps=fps,
                size_mb=scene_mb,
            ))

        added = len(keep)
        total = len(self.joiner_list)
        self.statusBar().showMessage(
            self.tr("Added %(count)d scene(s) from %(name)s "
                    "(%(total)d in joiner list).")
            % {"count": added, "name": os.path.basename(source),
               "total": total}, 5000)

        self.info_panel.update_info()

    def edit_joiner_list(self):
        """Joiner -> Edit Joiner List.  Opens the joiner editing dialog."""
        from ui.joiner_dialog import JoinerDialog

        dialog = JoinerDialog(
            self.joiner_list, joiner_dir=self._start_dir("export"), parent=self)
        if dialog.exec():
            self.joiner_list = dialog.result_list()
            if dialog.entry_to_edit is not None:
                self._load_joiner_entry(dialog.entry_to_edit)
            elif getattr(dialog, "create_requested", False):
                self.create_joiner_video(
                    clear_after=dialog.clear_after_requested())
            elif getattr(dialog, "queue_requested", False):
                self.queue_joiner_to_batch(
                    clear_after=dialog.clear_after_requested())
        self.info_panel.update_info()
        self.setFocus()

    def _joiner_render_plan(self):
        """The checks and the one question a join needs before it can run.

        Shared by Create Video and Queue to Batch, so both ask exactly the
        same things.  Returns (entries, reencode_target) - reencode_target is
        None for a lossless join - or None if the join cannot or should not
        go ahead (empty list, missing recordings, or the user declined the
        re-encode).
        """
        entries = list(self.joiner_list.entries)
        if not entries:
            QMessageBox.information(
                self, self.tr("Joiner"),
                self.tr("The joiner list is empty.  Add one or more scenes first "
                "(Joiner -> Add Current Project To Joiner List)."))
            return

        from project.joiner import JoinerEntry
        missing = [e for e in entries
                   if e.kind != JoinerEntry.KIND_TITLE and not e.exists]
        if missing:
            names = "\n".join(os.path.basename(e.source) for e in missing[:8])
            QMessageBox.warning(
                self, self.tr("Joiner"),
                self.tr("Some entries refer to files that can't be found, so the video "
                "can't be created:\n\n%s") % (names,))
            return

        # Quick header-only scan.  If the scenes don't share a format - or the
        # list includes a title card (which can't be stream-copied alongside
        # broadcast) - offer to re-encode everything to a common format.
        from export.joiner_render import (
            scan_join_compatibility, recommended_target)
        compatible, formats = scan_join_compatibility(entries)
        has_title = any(e.kind == JoinerEntry.KIND_TITLE for e in entries)
        has_fade = any(
            (getattr(e, "fade_in", 0.0) or getattr(e, "fade_out", 0.0))
            for e in entries
        )
        reencode_target = None
        if (not compatible) or has_title or has_fade:
            tw, th, tfps = recommended_target(entries)
            # Each reason is a translated clause of the question below, and
            # so is the word joining them - they used to stay English.
            reasons = []
            if not compatible:
                reasons.append(self.tr("the scenes don't all use the same "
                                       "format"))
            if has_title:
                reasons.append(self.tr("the list includes a title card"))
            if has_fade:
                reasons.append(self.tr("a fade is set on one or more clips"))
            reason = reasons[0]
            for more in reasons[1:]:
                reason = self.tr("%(first)s and %(second)s") % {
                    "first": reason, "second": more}
            detail = (self.tr("\n\nFormats found:\n%s") % (formats,)
                      if formats else "")
            resp = QMessageBox.question(
                self, self.tr("Joiner"),
                self.tr("Because %s, the whole video will be re-encoded to a common "
                "format:%s\n\n"
                "    H.264, %d×%d, %d fps, AAC stereo\n\n"
                "Lower-resolution scenes are upscaled to match the highest. "
                "This re-encodes everything, so it's slower and slightly "
                "reduces quality.\n\nGo ahead?")
                % (reason, detail, tw, th, tfps),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if resp != QMessageBox.StandardButton.Yes:
                return None
            reencode_target = (tw, th, tfps)
        return entries, reencode_target

    def queue_joiner_to_batch(self, clear_after=False):
        """Joiner -> Queue Joiner List to Batch.

        The Joiner's equivalent of the editor's Queue to Batch: the list is
        written, as it stands, into the batch queue's staging folder and added
        as a job.  The batch renders it with the Joiner's own renderer, using
        the Batch Manager's profile and output folder like any other job.  The
        same checks and re-encode question as Create Video come first, and the
        answer travels with the job, so the batch never has to ask.
        """
        import time
        from batch.controller import staging_dir
        from project.joiner import (JoinerList, JOINER_EXT, joined_stem,
                                    save_queued)

        plan = self._joiner_render_plan()
        if plan is None:
            return
        entries, reencode_target = plan

        stem = joined_stem(entries)
        queue_dir = staging_dir()
        try:
            os.makedirs(queue_dir, exist_ok=True)
            path = os.path.join(
                queue_dir, "%s - %s%s" % (
                    stem, time.strftime("%Y%m%d-%H%M%S"), JOINER_EXT))
            snapshot = JoinerList()
            snapshot.entries = list(entries)
            save_queued(path, snapshot, reencode_target)
        except OSError as exc:
            QMessageBox.warning(
                self, self.tr("Queue to Batch"),
                self.tr("The joiner list could not be queued:\n\n%s") % exc)
            return

        self.batch_controller.add_job(path)
        if clear_after:
            self.joiner_list.clear()
            self.info_panel.update_info()
        self.statusBar().showMessage(
            self.tr("Queued to batch: %(name)s (%(profile)s). "
                    "Open Tools \u2192 Batch Manager to run it.")
            % {"name": stem, "profile": self.batch_controller.default_profile},
            8000,
        )

    def create_joiner_video(self, clear_after=False):
        """Joiner -> Create Video From Joiner List.

        Renders each scene and joins them into one output file (a stream-copy
        join, for entries that share the same format).
        """
        from export.joiner_render import JoinerRenderWorker
        from project.joiner import JoinerEntry

        plan = self._joiner_render_plan()
        if plan is None:
            return
        entries, reencode_target = plan

        # Same Save Video dialogue used everywhere else - pick a full output
        # profile (container, video, crop, aspect, audio) and destination in
        # one step.  The suggested name is built from the first real scene, and
        # the profile carries the last-used container.
        from ui.save_video_dialog import SaveVideoDialog

        stem = "Joined Video"
        sample_source = ""
        source_ext = ".ts"
        for entry in entries:
            if entry.kind != JoinerEntry.KIND_TITLE and entry.source:
                stem = "%s - Joined" % (
                    os.path.splitext(os.path.basename(entry.source))[0],)
                sample_source = entry.source
                source_ext = os.path.splitext(entry.source)[1] or ".ts"
                break
        suggested = os.path.join(self._start_dir("export") or "", stem)

        # Opened exactly as Save Video is from the editor: Match Source, and no
        # profile carried over from last time.  The joiner used to remember the
        # container it last wrote, which could not identify a profile - four of
        # the stock ones are MKV - so it landed on an arbitrary one and stuck
        # there.  Remembering the profile by name instead would have worked,
        # but nothing else in the application remembers a profile between
        # sessions and the joiner has no reason to be the exception.
        dialog = SaveVideoDialog(
            self.config, suggested, source_ext, self,
            default_container="match",
            sample_source=sample_source,
            protected=[e.source for e in entries
                       if e.kind != JoinerEntry.KIND_TITLE and e.source],
        )
        if dialog.exec() != QDialog.Accepted:
            return
        out = dialog.result_path()
        profile = dialog.result_profile()
        out_format = profile.container

        # MKV without mkvmerge still works and stays lossless - the audio just
        # lands in a less-portable wrapper.  Warn so the choice is informed.
        if out_format == "mkv" and not self._mkvmerge_available():
            reply = QMessageBox.question(
                self,
                self.tr("mkvmerge not found"),
                self.tr("mkvmerge (mkvtoolnix) isn't installed or set in Settings.\n\n"
                "MKV export will still work and stays lossless, but the audio "
                "is stored in a less-portable wrapper that some video players "
                "may reject, rather than native AAC.\n\n"
                "Installing mkvtoolnix - or pointing Settings > Paths at an "
                "mkvmerge - gives the portable, widely-compatible result.\n\n"
                "Export to MKV anyway?"),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        from export.joiner_render import join_free_space_check
        if not self._room_to_save(
                join_free_space_check(entries, out, profile)):
            return

        self._remember_dir("export", out)

        from export.joiner_render import JoinExportAdapter
        from ui.export_dialogs import ExportProgressDialog

        # The same window a normal export uses - Abort, and Send to Batch
        # for when a long re-encode is more waiting than you wanted.  The
        # adapter translates the Joiner's reports into an export's, so the
        # window and, after a hand-over, the Batch Manager can follow it.
        progress = ExportProgressDialog(
            self.tr("Creating %s") % os.path.basename(out), self)
        progress.setWindowTitle(self.tr("Create Joined Video"))

        worker = JoinerRenderWorker(
            entries, out, profile, reencode_target, self)
        adapter = JoinExportAdapter(worker, self)
        self._joiner_worker = adapter         # keep a reference while it runs

        def on_done(stats):
            from ui.export_dialogs import ExportCompleteDialog

            progress.close()
            path = stats.get("out_path", out)
            self.statusBar().showMessage(
                self.tr("Joined video created: %s")
                % os.path.basename(path), 6000)
            if clear_after:
                self.joiner_list.clear()
            self._joiner_worker = None
            # The same summary a plain export gets, rather than a one-line
            # box.  A join is the operation where the figures matter most: it
            # can combine several recordings and normalise them to one shape,
            # and the dialog is where that gets reported.
            ExportCompleteDialog(stats, self).exec()

        def on_failed(message):
            progress.close()
            self._joiner_worker = None
            QMessageBox.critical(
                self, self.tr("Joiner"),
                self.tr("Could not create the joined video:\n\n%s") % (message,))

        def on_cancelled():
            progress.close()
            self._joiner_worker = None

        adapter.progress.connect(progress.update_progress)
        adapter.finished_ok.connect(on_done)
        adapter.failed.connect(on_failed)
        adapter.cancelled.connect(on_cancelled)
        progress.set_abort_callback(adapter.cancel)
        progress.set_batch_callback(
            lambda: self._send_join_to_batch(
                adapter, entries, reencode_target, profile, out, progress,
                clear_after))
        adapter.start()
        progress.show()

    def _send_join_to_batch(self, adapter, entries, reencode_target, profile,
                            out_path, progress, clear_after):
        """Hand a join that is already running to the Batch Manager.

        The join's equivalent of sending an export to the batch: the render
        carries on untouched - nothing restarts, and the file still lands
        where you chose - while the Batch Manager takes over reporting it.
        The list is written into the queue as it would be by Queue to Batch,
        so the job has something to point at if it ever needs re-running.
        Returns True if handed over.
        """
        import time
        from batch.controller import staging_dir
        from project.joiner import (JoinerList, JOINER_EXT, joined_stem,
                                    save_queued)

        controller = self.batch_controller
        stem = joined_stem(entries)
        try:
            os.makedirs(staging_dir(), exist_ok=True)
            path = os.path.join(
                staging_dir(), "%s - %s%s" % (
                    stem, time.strftime("%Y%m%d-%H%M%S"), JOINER_EXT))
            snapshot = JoinerList()
            snapshot.entries = list(entries)
            save_queued(path, snapshot, reencode_target)
        except OSError as exc:
            QMessageBox.warning(
                self, self.tr("Send to Batch"),
                self.tr("The joiner list could not be queued:\n\n%s") % exc)
            return False

        # Take the Joiner's handlers off first: the completion dialog belongs
        # to a join you are watching, not one finishing in the background.
        for signal in (adapter.progress, adapter.finished_ok,
                       adapter.failed, adapter.cancelled):
            try:
                signal.disconnect()
            except (TypeError, RuntimeError):
                pass

        controller.adopt_export(
            adapter, path, getattr(profile, "name", "") or "", out_path,
            percent=progress.current_percent(), phase="join",
        )
        self._joiner_worker = None
        if clear_after:
            self.joiner_list.clear()
            self.info_panel.update_info()
        log.info("Join handed to the Batch Manager: %s -> %s", stem, out_path)
        self.statusBar().showMessage(
            self.tr("Export moved to the Batch Manager - it carries on in the "
                    "background. Tools → Batch Manager to watch it."),
            8000,
        )
        return True

    def _load_joiner_entry(self, entry):
        """Load a joiner entry back into the editor (the dialog's Edit
        selection).  The source is reopened with just this scene kept."""
        if not entry.source or not os.path.exists(entry.source):
            QMessageBox.warning(
                self, self.tr("Joiner"),
                self.tr("That entry's file could no longer be found:\n\n%s")
                % (entry.source,))
            return

        import tempfile
        from project.swproj import save_swproj_from_cuts

        # Write the scene's cut list to a temporary project and load it the
        # same way Open Project does.  Snipwright's own format, as every file
        # Snipwright writes for itself is.  A single reused path is fine: only
        # one Edit selection can be in flight at a time, and load_project_file
        # reads the file during its deferred after-index step.
        tmp = os.path.join(tempfile.gettempdir(),
                           "snipwright-joiner-edit.swproj")
        save_swproj_from_cuts(
            tmp, entry.source, entry.cuts, entry.total_duration,
            made_by="person")
        self.load_project_file(tmp, title=self.tr("Edit Joiner Selection"),
                               remember=False)

    def _add_files_to_joiner(self, filenames):
        """Open Video with several files selected: confirm and reorder in the
        Open Multiple Files dialogue, then add each file - whole - to the
        Joiner list and open it (as VideoReDo does)."""
        from ui.multi_open_dialog import MultiOpenDialog
        from project.joiner import JoinerEntry
        from utils.timecode import seconds_to_timecode
        from export.crop import source_duration, source_fps

        dialog = MultiOpenDialog(filenames, self)
        if dialog.exec() != QDialog.Accepted:
            return
        paths = dialog.result_paths() or []

        added, failed = 0, []
        for path in paths:
            try:
                duration = float(source_duration(path))
                fps = float(source_fps(path)) or 25.0
            except Exception:
                duration, fps = 0.0, 25.0
            if duration <= 0:
                failed.append(os.path.basename(path))
                continue
            try:
                size_mb = os.path.getsize(path) / (1024 * 1024)
            except OSError:
                size_mb = 0.0
            # A whole file is a scene spanning the full length with no cuts -
            # the exact shape add_current_to_joiner produces for an untouched
            # recording, so the render pipeline treats it identically.
            self.joiner_list.add(JoinerEntry(
                kind=JoinerEntry.KIND_SCENE,
                source=path,
                description="%s - %s" % (
                    seconds_to_timecode(0.0), seconds_to_timecode(duration)),
                start=0.0,
                end=duration,
                cuts=[],
                total_duration=duration,
                fps=fps,
                size_mb=size_mb,
            ))
            added += 1

        if failed:
            QMessageBox.warning(
                self, self.tr("Open Multiple Files"),
                self.tr("These files could not be read and were not added:")
                + "\n\n" + "\n".join(failed))
        if added:
            self.statusBar().showMessage(
                self.tr("Added %(count)d file(s) to the joiner list "
                        "(%(total)d entries).")
                % {"count": added, "total": len(self.joiner_list)},
                5000)
            self.info_panel.update_info()
            self.edit_joiner_list()
