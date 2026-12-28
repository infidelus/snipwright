"""The main window's advert detection and Chalkline's learning.

Detection: Tools -> Detect Commercials, which runs the detector chosen in
Settings (Chalkline, or Comskip) on the open recording and makes its
breaks the scene list, and the record of what the detector did.

Learning: after a project is saved or a save is made, Chalkline learns the
channel's logo from the cuts - if the user corrected what it found - one
recording at a time in the background, with the indicator in the status
bar and a quiet report when it finishes.

MainWindow takes these methods on from ChalklineActions, so they work on
the window's own state - self.config, self.current_filename, self.index,
self.selection and the rest - exactly as when they were written in main.py.
This module imports nothing from main.py.

Translation: lupdate files these strings under the ChalklineActions context.
PySide6 looks a translation up under the window's own class first and then
under each class it inherits from, so they are found at run time.
"""

import logging
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox, QProgressDialog

# The window's own logger, so these lines read in the log exactly as before.
log = logging.getLogger("snipwright")

# How many logo-learning jobs may wait behind the one running.
#
# Learning decodes a whole recording, so a pass takes minutes and only one
# runs at a time.  Without a cap, editing a folder of recordings in one
# sitting would queue a decode for every save and leave the application
# working for hours after the user had finished.  Eight is well past what
# anyone edits in one sitting and still bounded; past that the newest save is
# dropped and the log says so, because a queue nobody will wait for is not
# more useful for being longer.
LEARN_QUEUE_MAX = 8


class ChalklineActions:
    """Advert detection and logo learning, for MainWindow to inherit."""

    # ---------------------------------------------------------------- #
    # Detection
    # ---------------------------------------------------------------- #

    def detect_commercials(self):
        """Detect the advert breaks in the open file and populate the
        timeline with the scenes that remain.

        Which detector runs is the user's choice (Settings > Advert
        detection), and it is the same choice the Watcher obeys.  Both
        workers hand back the path to an EDL, so everything past the
        construction below is shared between them.
        """
        if not self.frames or self.index is None:
            QMessageBox.information(
                self,
                self.tr("Detect Commercials"),
                self.tr("Open a video first."),
            )
            return

        detector = str(
            self.config.get("settings", {}).get("ad_detector", "chalkline")
        ).lower()

        if detector == "comskip":
            from repair.comskip import ComskipWorker

            name = "Comskip"
            binary = self.config.get("paths", {}).get("comskip_binary", "")
            ini = self.config.get("paths", {}).get("comskip_ini", "")

            # Same per-channel .ini selection the Watcher uses (Settings >
            # Advert detection), matched against the open recording's
            # filename.
            if self.config.get("paths", {}).get("comskip_ini_by_channel",
                                                False):
                from repair.comskip import pick_comskip_ini
                picked = pick_comskip_ini(self.current_filename, ini)
                if picked != ini:
                    log.info(
                        "Detect Commercials: using channel Comskip .ini: %s",
                        os.path.basename(picked),
                    )
                ini = picked

            # Only Comskip needs something installed.  This check must never
            # run for Chalkline: it is built in, and the people who have
            # never installed Comskip are exactly the ones Chalkline is there
            # for.
            if not binary or not os.path.isfile(binary):
                QMessageBox.information(
                    self,
                    self.tr("Detect Commercials"),
                    self.tr("The Comskip program hasn't been set yet.\n\n"
                    "Add the path to Comskip (and optionally its .ini file) "
                    "in Tools > Settings > Advert detection, or switch to "
                    "Chalkline there - it is built in and needs no setup."),
                )
                return

            def make_worker():
                return ComskipWorker(binary, ini, self.current_filename, self)
        else:
            from repair.chalkline_worker import ChalklineWorker

            name = "Chalkline"

            def make_worker():
                return ChalklineWorker(self.current_filename, self)

        if self.selection.ranges and not self._untouched_cut_mode():
            confirm = QMessageBox.question(
                self,
                self.tr("Detect Commercials"),
                self.tr("This will replace your current scene markers with the "
                "detected scenes. Continue?"),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if confirm != QMessageBox.Yes:
                return

        progress = QProgressDialog(
            self.tr("Detecting commercials (%s)…") % name,
            self.tr("Cancel"),
            0,
            100,
            self,
        )
        progress.setWindowTitle(self.tr("Detect Commercials"))
        # Blocks the editor while it runs (Cancel still works).  It did not -
        # Qt's progress dialog is not modal unless told - so another recording
        # could be opened mid-job and the result landed on THAT one: a
        # detection's cuts applied to the wrong file (code scan, 2026-11-13).
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(0)

        # Size the dialog for the longest label it will ever show, before it
        # is shown.  QProgressDialog otherwise sizes itself to whatever text
        # it starts with, then elides anything longer - so the "pass 2"
        # message arrived truncated *and* made the dialog jump wider partway
        # through detection.  Measuring the text rather than hard-coding a
        # width keeps this right in German too, where the string is longer.
        finishing = self.tr("Detecting commercials (%s) - working out where "
                            "the breaks are…") % name
        widest = max(
            (self.tr("Detecting commercials (%s) - pass %s…") % (name, 8),
             finishing),
            key=progress.fontMetrics().horizontalAdvance)
        margin = 80        # dialog margins, plus room for a wider pass number
        progress.setMinimumWidth(
            progress.fontMetrics().horizontalAdvance(widest) + margin
        )

        progress.setValue(0)

        worker = make_worker()
        self._detect_worker = worker
        generation = getattr(self, "_load_generation", 0)

        def _on_detect_progress(pct, pass_no):
            # Both detectors report a percentage that restarts partway
            # through, for different reasons: Comskip rescans a file from the
            # beginning when it cannot settle on a logo - one Sky Mix
            # recording took three passes - and Chalkline runs two or three
            # separate passes over the recording by design.  Either way the
            # bar legitimately drops back to 0, and naming the pass keeps
            # that from reading as a crash and restart.
            # Chalkline's "pass" 4 is the analysis after its three passes
            # (see _PASS_NUMBERS) - named, not numbered.  Comskip never
            # reports more than three.
            if pass_no == 4 and name == "Chalkline":
                progress.setLabelText(finishing)
            elif pass_no > 1:
                progress.setLabelText(
                    self.tr("Detecting commercials (%s) - pass %s…")
                    % (name, pass_no)
                )
            progress.setValue(pct)

        worker.progress.connect(_on_detect_progress)

        def _done(edl_path):
            from project.edl import load_edl
            progress.close()
            if not self._still_open(generation, name):
                worker.cleanup()
                self._detect_worker = None
                return
            try:
                keep_ranges, _ = load_edl(edl_path, self.index)
            except Exception as exc:
                QMessageBox.warning(
                    self,
                    self.tr("Detect Commercials"),
                    self.tr("%s finished but its output could not be read:"
                            "\n\n%s") % (name, exc),
                )
                worker.cleanup()
                self._detect_worker = None
                return

            worker.cleanup()
            self._detect_worker = None

            self._log_detection_info(name, getattr(worker, "info", None))

            if not keep_ranges:
                QMessageBox.information(
                    self,
                    self.tr("Detect Commercials"),
                    self.tr("%s found no commercials to remove (the whole "
                            "file is one scene).") % name,
                )
                return

            self.selection.ranges = list(keep_ranges)
            self.scenes.markers = []
            self._refresh_scenes_from_selection()

            # What the detector proposed, for this recording.  Saving these
            # cuts back unchanged tells Chalkline only that it agreed with
            # itself, so the learning pass can skip a settled channel rather
            # than spend minutes decoding to learn nothing - see
            # _project_was_corrected().
            self._proposed_ranges = (self.current_filename,
                                     list(keep_ranges),
                                     str(name).lower())

            # Jump to the start of the first detected scene.
            self.goto_frame(keep_ranges[0][0])

            self.statusBar().showMessage(
                self.tr("%(detector)s found %(count)d scene(s).")
                % {"detector": name, "count": len(keep_ranges)}
            )

        def _fail(message):
            progress.close()
            worker.cleanup()
            self._detect_worker = None
            QMessageBox.warning(
                self,
                self.tr("Detect Commercials"),
                message,
            )

        worker.finished_ok.connect(_done)
        worker.failed.connect(_fail)
        progress.canceled.connect(worker.cancel)

        worker.start()

    def _untouched_cut_mode(self):
        """True when Cut Mode still has only its starting selection.

        Cut Mode opens a recording with the whole programme selected, so a
        plain "is anything selected?" test asked whether to replace the
        scenes before the user had marked anything (Discussion #23).  This is
        that starting state and nothing more: one range covering every frame,
        IN and OUT either unset or still on the first and last frames where
        markers_at_edges() puts them when a recording opens, no chapter
        markers and no project loaded.  Any real cut, scene, marker or
        project still gets the question (2.22.0).
        """
        if self._edit_mode() != "cut" or not self.frames:
            return False
        if getattr(self, "current_project_path", None):
            return False
        sel = self.selection
        last = len(self.frames) - 1
        if sel.ranges != [(0, last)]:
            return False
        if (sel.pending_in, sel.pending_out) not in ((None, None), (0, last)):
            return False
        return not getattr(self.scenes, "markers", None)

    def _log_detection_info(self, name, info):
        """Record what the detector actually did, not just what it found.

        The command line prints this and the GUI threw it away, which left no
        way to tell a break found by a remembered logo from one found by the
        corner search - and therefore no way to tell whether learning a logo
        had made any difference at all. The same question the log below
        answers for the Watcher.
        """
        if not info:
            return
        log.info(
            "%s: logo %s brackets, shape %s, sar %s, anchors %s, "
            "coincidence %s",
            name,
            info.get("logo_brackets", 0), info.get("shape_brackets", 0),
            info.get("sar_brackets", 0), info.get("anchor_brackets", 0),
            info.get("coincidence_brackets", 0),
        )
        if info.get("mask_unfit") is not None:
            log.info(
                "  remembered %spx %s logo not used: it matches only %.1f%% "
                "of this recording",
                info.get("mask_pixels"), info.get("mask_kind"),
                100 * info["mask_unfit"],
            )
        elif info.get("mask_brackets"):
            log.info(
                "  remembered %spx %s logo supplied %s bracket(s)",
                info.get("mask_pixels"), info.get("mask_kind"),
                info["mask_brackets"],
            )
        elif info.get("mask_pixels"):
            log.info(
                "  remembered %spx %s logo was found but supplied no brackets",
                info.get("mask_pixels"), info.get("mask_kind"),
            )
        if info.get("sound_breaks"):
            log.info(
                "  %d break(s) added where 5.1 sound went to stereo and "
                "back: %s", len(info["sound_breaks"]),
                ", ".join("%.2f - %.2f" % m for m in info["sound_breaks"]),
            )
        if info.get("sound_stretched"):
            log.info(
                "  %d break(s) stretched to the stereo around them: %s",
                len(info["sound_stretched"]),
                ", ".join("%.2f - %.2f -> %.2f - %.2f" % (a + b)
                          for a, b in info["sound_stretched"]),
            )
        if info.get("sound_snaps"):
            log.info(
                "  %d break edge(s) moved onto a switch between 5.1 and "
                "stereo: %s", len(info["sound_snaps"]),
                ", ".join("%.2f -> %.2f" % m for m in info["sound_snaps"]),
            )
        if info.get("reason"):
            log.info("  no breaks reported: %s", info["reason"])

    # ---------------------------------------------------------------- #
    # Learning
    # ---------------------------------------------------------------- #

    def _maybe_learn_logo(self, vprj_path):
        """Teach Chalkline this channel's logo from the project just saved.

        Runs only for an edit a person made and saved.  Learning from an
        unattended detection would teach Chalkline from its own guesses, so
        the Watcher never calls this - see process_recording() in
        watch/engine.py.

        Silent by design.  The user asked to save a project, not to train a
        detector, so nothing here may block them, prompt them, or fail
        loudly.  Most saves teach it nothing and that is the expected
        outcome, not a fault worth reporting.
        """
        settings = self.config.get("settings", {})
        if str(settings.get("ad_detector", "chalkline")).lower() != "chalkline":
            return
        if not settings.get("chalkline_learn", True):
            return
        if not self.current_filename or not vprj_path:
            return
        if not vprj_path.lower().endswith((".vprj", ".swproj")):
            return
        # One learn at a time, but the rest are QUEUED rather than dropped.
        #
        # This used to return here whenever a worker was running, so saving a
        # second recording while the first was still learning threw that
        # second lesson away silently - the user had to notice and save
        # again.  The comment justified it as stopping a double Ctrl+P
        # doubling the load, which is right for the SAME project saved twice
        # and wrong for a different recording, and a bare "is something
        # running" test cannot tell those apart.  So de-duplicate on the
        # actual job, and queue anything genuinely new.
        job = (self.current_filename, vprj_path)
        if getattr(self, "_learn_worker", None) is not None:
            running = getattr(self, "_learn_current", None)
            if job == running or job in self._learn_queue:
                return                      # same recording again - ignore
            if len(self._learn_queue) >= LEARN_QUEUE_MAX:
                # An unattended batch could otherwise queue hundreds of
                # decodes, each one minutes long.  Dropping the newest is
                # the honest choice: the queue is already longer than anyone
                # will wait for, and the log says so.
                log.info("Chalkline learn queue is full (%d) - not queuing %s",
                         LEARN_QUEUE_MAX, os.path.basename(vprj_path))
                return
            self._learn_queue.append(job)
            log.info("Chalkline queued %s for learning (%d waiting)",
                     os.path.basename(vprj_path), len(self._learn_queue))
            self._update_learn_status()
            return

        self._start_learn(job)

    def _note_detector_project(self, data, index):
        """Recognise a project whose cuts are still the detector's own.

        A Watcher project opened here and saved or exported unchanged counted
        as a correction - unlike the same cuts from Detect Commercials run in
        the editor - because nothing told the editor where they came from.
        So it was relabelled as made by a person and taught Chalkline as
        though someone had checked it (code scan, 2026-11-13).

        A .swproj says so itself.  A .vprj cannot, so its cuts are compared
        with the detector's answer kept for this recording
        (utils/field_answers.py), within a couple of frames - unless a
        correction has been saved since, which makes the project a person's.
        """
        try:
            prov = getattr(data, "provenance", None) or {}
            made_by = prov.get("made_by")
            if prov:
                if made_by in ("chalkline", "comskip") \
                        and not prov.get("reviewed"):
                    self._proposed_ranges = (self.current_filename,
                                             list(data.keep_ranges), made_by)
                return
            from utils.field_answers import detector_answer
            from project.vprj import cuts_seconds_from_keeps
            record = detector_answer(self.original_source
                                     or self.current_filename)
            if not record or record.get("user"):
                return
            mine, _duration = cuts_seconds_from_keeps(data.keep_ranges, index)
            theirs = record.get("cuts") or []
            tolerance = 2.5 / float(getattr(index, "fps", 25) or 25)
            if len(mine) == len(theirs) and all(
                    abs(a - c) <= tolerance and abs(b - d) <= tolerance
                    for (a, b), (c, d) in zip(mine, theirs)):
                self._proposed_ranges = (
                    self.current_filename, list(data.keep_ranges),
                    str(record.get("detector") or "chalkline").lower())
        except Exception:
            log.debug("Could not tell whether the project is the detector's",
                      exc_info=True)

    def _project_was_corrected(self, recording):
        """Did the user change what the detector proposed for this recording?

        True whenever there is nothing to compare against - cuts made by hand,
        a project opened from disk, a detection run in an earlier session.
        Those are all worth learning from.  Only cuts saved back exactly as
        the detector proposed them count as agreement.
        """
        proposed = getattr(self, "_proposed_ranges", None)
        if not proposed or proposed[0] != recording:
            return True
        ranges = [tuple(r) for r in self.selection.ranges]
        return ranges != [tuple(r) for r in proposed[1]]

    def _start_learn(self, job):
        """Begin one learning pass.  Returns True if a worker was started."""
        recording, vprj_path = job
        try:
            from repair.chalkline_worker import ChalklineLearnWorker
        except Exception:
            log.debug("Chalkline learning unavailable", exc_info=True)
            return False

        worker = ChalklineLearnWorker(
            recording, vprj_path, self,
            corrected=self._project_was_corrected(recording),
        )
        self._learn_worker = worker
        self._learn_current = job
        worker.started_learning.connect(self._on_learn_started)
        worker.finished_learning.connect(self._on_learn_finished)
        worker.finished.connect(self._clear_learn_worker)
        worker.start()
        return True

    def _clear_learn_worker(self):
        """Finish one pass and start the next, if anything is waiting."""
        self._learn_worker = None
        self._learn_current = None
        # Drain rather than stop at the first failure: a recording that has
        # been deleted since it was queued should not strand everything
        # behind it.
        while self._learn_queue:
            if self._start_learn(self._learn_queue.pop(0)):
                break
        self._update_learn_status()
        # A working copy saved from may have been waiting on that pass.
        self._tidy_saved_copies()

    def _update_learn_status(self):
        """Keep the status-bar indicator in step with the queue.

        Called on every transition rather than only on start and finish, so
        the count stays truthful when a save is queued behind a running pass.
        """
        label = getattr(self, "learn_status", None)
        if label is None:
            return
        if getattr(self, "_learn_worker", None) is None:
            label.hide()
            label.clear()
            return
        channel = getattr(self, "_learn_channel", None)
        waiting = len(self._learn_queue)
        if channel:
            text = self.tr("Learning %s's logo…") % channel
        else:
            text = self.tr("Learning this channel's logo…")
        if waiting:
            text += self.tr(" (%d waiting)") % waiting
        label.setText(text)
        label.setToolTip(self.tr(
            "Chalkline is learning from the project you saved, so it can "
            "detect adverts on this channel more accurately next time. "
            "This runs in the background and takes a few minutes."))
        label.show()

    def _log_learn_detail(self, info):
        """Everything the learning pass measured, into the log.

        Written because a user reported that no logo was stored and the log
        said only "no logo clear enough to remember" - which names the
        outcome and none of the evidence.  learn_mask() had already worked
        out the peak contrast it saw, the threshold it needed, and which of
        the compactness tests refused the mask, and all of it was discarded
        before it reached the log.  A user cannot be asked to reproduce a
        three-hour decode to answer a question the first run had already
        answered.

        The timing is here for a second reason.  Learning runs the whole of
        detect() - ffmpeg over the audio, a full decode, shape_track and
        logo_track - so it should cost roughly what a detection run costs on
        the same recording.  The same report showed 30 seconds against a
        three-hour HD recording where a corpus run of the same channel takes
        at least six minutes.  Printing the elapsed time beside the
        recording's length turns that from a suspicion into something the
        next log settles by itself.
        """
        for trial in info.get("trials", []):
            log.info(
                "  %dpx logo: seen in %.0f%% of the programme, %d break(s) "
                "it would have invented%s",
                trial["count"], 100 * trial["prog"], trial["false"],
                "" if trial["fitted"] else ", and it does not fit at all",
            )
        if info.get("trials"):
            log.info("  %s is now using the %dpx logo of the %d it holds",
                     info.get("label") or info.get("channel", "this channel"),
                     info.get("active_count", 0), info.get("masks_held", 0))

        secs = info.get("elapsed")
        dur = info.get("duration")
        if secs is not None:
            if dur:
                log.info("Chalkline learning pass: %.1fs for a %.0fs "
                         "recording (%.0fx real time)",
                         secs, dur, (dur / secs) if secs > 0 else 0.0)
            else:
                log.info("Chalkline learning pass: %.1fs", secs)
        # A decode that stopped early looks exactly like a channel with a
        # faint logo unless the frame count is said out loud.
        got = info.get("analysis_frames")
        want = info.get("analysis_expected")
        if got is not None:
            if want:
                pct = 100.0 * got / want
                log.info("Chalkline analysed %d frames of an expected %d "
                         "(%.0f%% of the recording)%s", got, want, pct,
                         " - THE DECODE STOPPED EARLY" if pct < 90.0 else "")
            else:
                log.info("Chalkline analysed %d frames", got)
        for line in info.get("report") or []:
            log.info("Chalkline logo candidate: %s", line)
        # The edge card (item 1u): learned whatever became of the logo -
        # Film4 has no logo and a card, so its learning pass ends "no logo
        # clear enough to remember" and still has something to say here.
        for line in info.get("card_report") or []:
            log.info("Chalkline %s", line)
        if info.get("card") is not None:
            log.info("Chalkline remembered an edge card for %s (%d held)",
                     info.get("label") or info.get("channel", "this channel"),
                     info.get("cards_held", 1))
        if info.get("markers_learned"):
            log.info("Chalkline remembered where %s's programmes start and "
                     "end (%d frame(s); %d project(s) held)",
                     info.get("label") or info.get("channel", "this channel"),
                     info["markers_learned"], info.get("marker_projects", 1))

    def _on_learn_started(self, channel):
        """Show that learning has begun, and keep showing it.

        The decode takes minutes.  The old notice was a 15-second
        showMessage(), so for almost all of that time nothing on screen said
        work was in progress - and a user with nothing else to process could
        reasonably close the application, which discards it.  The indicator
        is a permanent widget and stays until the queue is empty.
        """
        log.info("Chalkline is learning %s's logo in the background.", channel)
        self._learn_channel = channel
        self._update_learn_status()

    def _on_learn_finished(self, info):
        """Report what learning made of the saved project - quietly.

        A learned logo is worth one line in the status bar: it changes how
        the next recording from that channel is detected, so silence would
        make that improvement look like luck.  Everything else goes to the
        log only.
        """
        self._log_learn_detail(info)
        # Advert-free channels (chalkline.NO_ADVERTS_AFTER): said once, when
        # it changes, because it changes how the channel is detected.
        adfree_label = info.get("label") or info.get("channel") or ""
        if info.get("adfree_now"):
            log.info("Chalkline: no adverts in %d corrected recordings from "
                     "%s - only their start and end will be looked for",
                     info.get("adfree_clean", 0), adfree_label)
            self.statusBar().showMessage(
                self.tr("Chalkline: %s has had no adverts in your last %d "
                        "corrections - from now on only the start and end "
                        "of its recordings will be trimmed.")
                % (adfree_label, info.get("adfree_clean", 0)), 15000)
        elif info.get("adfree_cleared"):
            log.info("Chalkline: %s has a cut mid-programme - breaks will be "
                     "looked for in its recordings again", adfree_label)
        if info.get("error"):
            log.warning("Chalkline could not learn from this project: %s",
                        info["error"])
            self._learn_channel = None
            return
        if info.get("settled"):
            # A settled channel skipping its pass - see SETTLE_AFTER.
            log.info("Chalkline: %s", info.get("skipped"))
            self._learn_channel = None
            return
        if info.get("now_settled"):
            channel = info.get("label") or info.get("channel", "this channel")
            log.info("Chalkline: %s's logo is now settled - confirmed by %d "
                     "corrected projects in a row; learning now runs on every "
                     "10th project only", channel, info["settle_streak"])
            self.statusBar().showMessage(
                self.tr("Chalkline's logo for %s is now settled - learning will "
                        "run on every 10th corrected project only.") % channel,
                15000,
            )
        if info.get("active_changed"):
            channel = info.get("label") or info.get("channel", "this channel")
            log.info("Chalkline changed which logo it uses for %s", channel)
            self.statusBar().showMessage(
                self.tr("Chalkline found a better logo for %s from your "
                        "edit - detection on this channel should improve.")
                % channel,
                15000,
            )
            self._learn_channel = None
            return
        if info.get("learned") and info.get("learned_active", True):
            channel = info.get("label") or info.get("channel", "this channel")
            kind = info.get("kind") or ""
            log.info(
                "Chalkline learned %s %s logo for %s: %d pixels, contrast %s",
                "an" if kind[:1].lower() in ("a", "e", "i", "o", "u")
                else "a", kind, channel,
                info["learned"], info.get("contrast"),
            )
            # Fifteen seconds rather than the usual few.  This arrives
            # minutes after the save that caused it, with nothing to warn
            # the user it is coming, so a message timed for something they
            # were watching for is far too brief.
            self.statusBar().showMessage(
                self.tr("Chalkline learned %s's logo from your edit - "
                        "detection on this channel should improve.")
                % channel,
                15000,
            )
            self._learn_channel = None
            return
        self._learn_channel = None
        if info.get("learned"):
            log.info(
                "Chalkline learned another %s logo for %s (%d pixels): it "
                "will be used if it does better than the one in use",
                info.get("kind") or "",
                info.get("label") or info.get("channel", "this channel"),
                info["learned"],
            )
            for line in info.get("report", []):
                log.debug("  %s", line)
            return
        log.info("Chalkline learned nothing from this project: %s",
                 info.get("skipped", "no reason given"))
        for line in info.get("report", []):
            log.debug("  %s", line)
