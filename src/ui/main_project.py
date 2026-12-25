"""The main window's projects and EDL cut lists.

Projects: File -> Open Project (.swproj, and VideoReDo's .vprj), Save
Project, Save Project As, the project written beside a finished save, and
finding the recording a project names when it has moved.  Unsaved changes:
the " *" in the title and the "save them as a project first?" question.
EDL: opening an EDL cut list onto a recording, and Save Project As .edl.

MainWindow takes these methods on from ProjectActions, so they work on the
window's own state - self.config, self.current_filename, self.selection,
self.index and the rest - exactly as when they were written in main.py.
This module imports nothing from main.py.

Translation: lupdate files these strings under the ProjectActions context.
PySide6 looks a translation up under the window's own class first and then
under each class it inherits from, so they are found at run time.
"""

import logging
import os

from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from utils.field_answers import record_user_answer
from utils.filters import video_open_filter
from utils.numfmt import decimal
from version import VERSION_STRING


def _with_project_extension(path, ext):
    """`path` with `ext` in place of a project or EDL extension.

    Only .swproj, .vprj and .edl are replaced, so a name that merely contains
    a dot ("Episode 1.5") keeps it and gets the extension added instead.
    """
    root, current = os.path.splitext(path)
    if current.lower() in (".swproj", ".vprj", ".edl"):
        return root + ext
    return path + ext

# The window's own logger, so these lines read in the log exactly as before.
log = logging.getLogger("snipwright")


class ProjectActions:
    """Projects, unsaved changes and EDL cut lists, for MainWindow to
    inherit."""

    #
    # Unsaved-changes tracking
    #
    # "Dirty" simply means the current scene list differs from the last state
    # we consider saved.  We snapshot that saved state on load, on Save
    # Project, and after a successful export (which, VRD-style, is treated as a
    # save point).  Comparing against a snapshot is robust - we don't have to
    # remember to flag every individual edit.
    #

    def _is_dirty(self):
        return sorted(self.selection.ranges) != self._saved_ranges

    def _update_title(self):
        if getattr(self, "current_filename", None):
            name = os.path.basename(self.current_filename)
            star = " *" if self._is_dirty() else ""
            self.setWindowTitle(f"{VERSION_STRING} - {name}{star}")
        else:
            self.setWindowTitle(VERSION_STRING)

    def _mark_saved(self):
        """Record the current scene list as the saved baseline."""
        self._saved_ranges = sorted(self.selection.ranges)
        self._update_title()

    def _confirm_discard_changes(self, title=None):
        """If there are unsaved scene edits, ask what to do.  Returns True if
        it's OK to proceed (the user saved or chose to discard), or False to
        abort the current action."""
        if not self._is_dirty():
            return True
        if title is None:
            title = self.tr("Unsaved changes")

        choice = QMessageBox.question(
            self,
            title,
            self.tr("You have unsaved changes to the scene list.\n\n"
            "Save them as a project before continuing?"),
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )

        if choice == QMessageBox.Cancel:
            return False

        if choice == QMessageBox.Discard:
            return True

        # Save: only proceed if the save actually succeeds (e.g. not cancelled
        # at the file picker).
        return bool(self.save_project())

    # ---------------------------------------------------------------- #
    # Projects
    # ---------------------------------------------------------------- #

    def _resolve_project_source(self, embedded_path):
        """Find the real, existing video file for a project's stored path.

        Tries, in order: the embedded path as-is; a WINE drive-mapping
        translation if it's a Windows path.  Returns an existing path, or None
        if neither resolves (the caller then prompts the user to locate it).
        """
        if embedded_path and os.path.isfile(embedded_path):
            return embedded_path

        # Windows path?  Try translating via WINE's drive mappings.
        if embedded_path and len(embedded_path) >= 2 and embedded_path[1] == ":":
            translated = self._translate_wine_path(embedded_path)
            if translated and os.path.isfile(translated):
                return translated

        return None

    def open_project(self):
        start = self._start_dir("project")
        path, _ = QFileDialog.getOpenFileName(
            self,
            self.tr("Import Project"),
            start,
            # .VPrj is included because that is the case Comskip actually
            # writes, and it matched neither of the two globs listed here
            # before - so the files this is most often pointed at were the
            # ones it could not see.
            self.tr("Projects and cut lists (*.swproj *.vprj *.VPrj *.VPRJ "
                    "*.edl *.EDL)"
                    ";;Snipwright Project (*.swproj)"
                    ";;VideoReDo Project (*.vprj *.VPrj *.VPRJ)"
                    ";;EDL cut list (*.edl *.EDL)"
                    ";;All files (*)"),
        )

        if not path:
            return

        self._remember_dir("project", path)
        if path.lower().endswith(".edl"):
            self.load_edl_file(path, self.tr("Import EDL"))
        else:
            self.load_project_file(path, self.tr("Import Project"))

    def load_project_file(self, path, title=None, remember=True):
        """Load a saved .swproj or .vprj into the editor and make it the current project
        (so Save Project / Ctrl+P overwrites it).  Shared by Import Project and
        the Batch Manager's per-row Edit button.  remember=False suppresses
        adding it to the Recent list (used for transient internal loads such as
        the Joiner's temporary edit project)."""
        from project.formats import load_project
        if title is None:
            title = self.tr("Import Project")

        # Bring the editor to the front - the Batch Manager may be on top of it.
        self.raise_()
        self.activateWindow()

        # Warn before discarding unsaved scene edits from the current video.
        if not self._confirm_discard_changes(title):
            return False

        if remember:
            self._remember_recent(path)

        # Read the project's stored source path first (cheap - just the
        # header) so we can find the video before building an index.
        try:
            embedded = self._project_source_path(path)
        except Exception as exc:
            QMessageBox.warning(
                self,
                title,
                self.tr("This project file could not be read:\n\n%s") % exc,
            )
            return False

        source = self._resolve_project_source(embedded)

        if source is None:
            # VRD-style "can't find the source, locate it?" prompt.
            choice = QMessageBox.question(
                self,
                self.tr("Locate video file"),
                self.tr(
                    "There was a problem opening the video file associated with "
                    "this project.\n"
                    "The original file may not exist or may be mapped to a "
                    "different drive or folder.\n\n"
                    "Original file: %s\n\n"
                    "Do you wish to manually search for the file?"
                ) % embedded,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if choice != QMessageBox.Yes:
                return False

            # Open the picker at the project's folder if it exists, else the
            # configured open-folder, else the OS default.
            start_dir = ""
            if embedded:
                folder = os.path.dirname(embedded)
                if os.path.isdir(folder):
                    start_dir = folder
            if not start_dir:
                start_dir = self._start_dir("open")

            source, _ = QFileDialog.getOpenFileName(
                self,
                self.tr("Locate video for project"),
                start_dir,
                video_open_filter(),
            )
            if not source:
                return False

        # Load the video, then apply the project's cuts/markers once the index
        # is ready (same deferred-after-load mechanism the QSF reload uses).
        def _apply(new_index):
            data = load_project(path, new_index)
            if getattr(data, "source_matches", None) is False:
                # A .swproj knows which recording it was made from; this is
                # not it (or it has been repaired since), so the cuts were
                # placed by time rather than by exact frame.  Worth knowing,
                # not worth stopping for - it is what a .vprj always does.
                log.info("Project %s was saved against a different copy of "
                         "the recording; its cuts were placed by time.",
                         os.path.basename(path))
            self.selection.ranges = list(data.keep_ranges)
            self.scenes.markers = list(data.markers)
            self._refresh_scenes_from_selection()
            self._note_detector_project(data, new_index)

            # Jump the cursor to the start of the first kept scene, as VRD does
            # on import, so the user lands where the content begins.
            if data.keep_ranges:
                self.goto_frame(data.keep_ranges[0][0])

            self.statusBar().showMessage(
                self.tr("Project loaded: %s") % os.path.basename(path)
            )

            # Remember this as the current project so "Save Project" (Ctrl+P)
            # overwrites it without prompting, VRD-style.
            self.current_project_path = path

            # A freshly imported project is, by definition, saved.
            self._mark_saved()

        self._pending_after_load = _apply
        self.original_source = source

        # Honour "Quick Stream Fix on open" for imported projects, the same way
        # Open Video does: repair first, then load the repaired copy once.  The
        # project stores times (100ns ticks), not frame numbers, so load_vprj
        # maps them onto whichever index we end up with - meaning we can repair
        # up-front rather than indexing the original, mapping, repairing and
        # indexing all over again.
        qsf_on_open = (
            self.config
            .get("settings", {})
            .get("qsf_on_open", False)
        )
        if qsf_on_open:
            self._open_with_qsf(source)
        else:
            self._load_file(source)
        return True

    @staticmethod
    def _project_source_path(path):
        """The recording a project names, read from the file's header.

        Raises if the file cannot be read, so the caller can say so.  A
        .swproj also finds a recording moved together with its project.
        """
        if path.lower().endswith(".swproj"):
            from project import swproj
            swproj.read(path)                       # raises if unreadable
            return swproj.read_source_filename(path)
        import xml.etree.ElementTree as ET
        root = ET.parse(path).getroot()
        fn = root.find("Filename")
        return fn.text.strip() if (fn is not None and fn.text) else ""

    def _cuts_made_by(self):
        """Who found the cuts being saved: the detector, if they are still
        exactly what it proposed for this recording, otherwise a person."""
        proposed = getattr(self, "_proposed_ranges", None)
        if (proposed and len(proposed) > 2
                and not self._project_was_corrected(self.current_filename)):
            return proposed[2]
        return "person"

    def _can_save_project(self, title):
        """Shared guard for the project-save actions."""
        if not self.frames or self.index is None:
            QMessageBox.information(self, title, self.tr("Open a video first."))
            return False
        if not self.selection.ranges:
            QMessageBox.information(
                self,
                title,
                self.tr("No scenes marked to keep. Mark at least one scene before "
                "saving a project."),
            )
            return False
        return True

    def _write_project(self, path, title):
        """Write the current cuts/markers to path, updating the current
        project and the remembered folder.  Returns True on success."""
        from project.formats import save_project

        try:
            save_project(
                path,
                self.selection.ranges,
                self.scenes.markers,
                self.current_filename,
                self.index,
                made_by=self._cuts_made_by(),
            )
        except Exception as exc:
            QMessageBox.warning(
                self,
                title,
                self.tr("The project could not be saved:\n\n%s") % exc,
            )
            return False

        self.current_project_path = path
        self._remember_dir("project", path)
        self.statusBar().showMessage(
            self.tr("Project saved: %s") % os.path.basename(path)
        )
        self._mark_saved()
        self._maybe_learn_logo(path)
        record_user_answer(self.current_filename, path, "save")
        return True

    def _autosave_project_on_export(self):
        """Write a project file alongside a successful export, the way VRD does.

        Saves to the already-associated project if there is one, otherwise to
        the Project Files folder under the original recording's name.  This is
        best-effort and quiet: the export itself is the real save point, so if
        the project can't be written we don't nag or block - we just skip it.
        """
        from project.formats import default_extension, save_project

        try:
            path = self.current_project_path

            if not path:
                project_dir = self._start_dir("project")
                if not project_dir:
                    project_dir = os.path.dirname(
                        self.original_source or self.current_filename
                    )
                os.makedirs(project_dir, exist_ok=True)
                base = self._original_base()
                path = os.path.join(
                    project_dir, base + default_extension(self.config))

            save_project(
                path,
                self.selection.ranges,
                self.scenes.markers,
                self.current_filename,
                self.index,
                made_by=self._cuts_made_by(),
            )

            self.current_project_path = path
            self._remember_dir("project", path)
            self.statusBar().showMessage(
                self.tr("Project saved: %s") % os.path.basename(path)
            )
        except Exception:
            # Still quiet in the window - the export is the real save point -
            # but no longer silent in the log as well.
            log.warning("The project could not be saved after the export",
                        exc_info=True)
        else:
            # An edit the user has just exported is the most trustworthy
            # ground truth there is - they backed it with a render.  Outside
            # the try, so a fault in learning can never be mistaken for the
            # autosave having failed.
            self._maybe_learn_logo(path)
            record_user_answer(self.current_filename, path, "export")

    def save_project(self):
        """Save to the current project file without prompting (VRD's Ctrl+P).
        If no project file is associated yet, fall back to Save Project As.
        Returns True on a successful save."""
        if not self._can_save_project(self.tr("Save Project")):
            return False

        if self.current_project_path:
            return self._write_project(self.current_project_path,
                                       self.tr("Save Project"))
        else:
            return self.save_project_as()

    def save_project_as(self):
        """Prompt for a file and save the project there (VRD's Ctrl+Shift+P).
        Returns True on a successful save."""
        from project.formats import default_extension
        if not self._can_save_project(self.tr("Save Project As")):
            return False

        if self.current_project_path:
            suggested = self.current_project_path
        else:
            base = os.path.splitext(
                os.path.basename(self.current_filename)
            )[0]
            start = self._start_dir("project")
            if not start:
                start = os.path.dirname(self.current_filename)
            suggested = os.path.join(
                start, base + default_extension(self.config))

        swproj_filter = self.tr("Snipwright Project (*.swproj)")
        vprj_filter = self.tr("VideoReDo Project (*.vprj)")
        edl_filter = self.tr("EDL cut list (*.edl)")
        extension_of = {swproj_filter: ".swproj", vprj_filter: ".vprj",
                        edl_filter: ".edl"}
        # Preselect the format of the project being saved over, else the
        # one chosen in Settings.
        preselect = (vprj_filter
                     if suggested.lower().endswith(".vprj") else swproj_filter)

        # Built here rather than with the one-step getSaveFileName(), which
        # gives nothing back until Save is pressed: choosing another format
        # has to change the extension in the name box as it happens, as the
        # Save Video dialog does.  Qt passes this through to the desktop's
        # own dialog on both Linux and Windows; whether a native dialog
        # honours a name change while it is open is up to the desktop, and
        # the check after Save below makes the file right either way.
        dialog = QFileDialog(self, self.tr("Save Project As"))
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile)
        dialog.setNameFilters([swproj_filter, vprj_filter, edl_filter])
        dialog.selectNameFilter(preselect)
        dialog.setDirectory(os.path.dirname(suggested))
        dialog.selectFile(os.path.basename(suggested))

        def on_format_chosen(name_filter):
            ext = extension_of.get(name_filter)
            if not ext:
                return
            shown = dialog.selectedFiles()
            current = shown[0] if shown else suggested
            changed = _with_project_extension(current, ext)
            if changed != current:
                dialog.selectFile(os.path.basename(changed))

        dialog.filterSelected.connect(on_format_chosen)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        files = dialog.selectedFiles()
        path = files[0] if files else ""
        chosen = dialog.selectedNameFilter()
        if not path:
            return False

        # The format chosen in the dialog decides, whatever the name says.
        # Before, the choice was only used when the name had NO extension -
        # and it always had one, because one is suggested - so choosing
        # VideoReDo with the name still ending .swproj saved a Snipwright
        # project, and choosing EDL saved "name.swproj.edl".  A project or
        # EDL extension on the name is replaced; any other text is kept.
        ext = extension_of.get(chosen)
        if ext is None:
            known = os.path.splitext(path)[1].lower()
            ext = (known if known in (".swproj", ".vprj", ".edl")
                   else default_extension(self.config))
        path = _with_project_extension(path, ext)

        # Export rather than save.  An EDL holds cut times and nothing else,
        # so it is offered here as a second format instead of as its own menu
        # entry - but it does not become the current project, because saving
        # to it again from Ctrl+P would drop the markers silently.
        if ext == ".edl":
            return self._write_edl(path, self.tr("Save Project As"))
        return self._write_project(path, self.tr("Save Project As"))

    # ---------------------------------------------------------------- #
    # EDL cut lists
    # ---------------------------------------------------------------- #

    def load_edl_file(self, path, title=None):
        """Apply an EDL's cut list to a video.

        An EDL carries no reference to the recording it describes - it is only
        a list of times - so unlike a .vprj it cannot name its own video.  If
        one is already open the cuts are applied to it; if not, the user is
        offered the same "locate the video" prompt a project gets when its
        source has moved, rather than the XML parse error this used to fail
        with.

        The EDL is deliberately *not* remembered as the current project.  It
        is an interchange format, not a project: it carries no markers and no
        source path, so letting Ctrl+P overwrite it would quietly replace the
        user's work with a lossy copy of it.
        """
        if title is None:
            title = self.tr("Import EDL")
        from project.edl import parse_edl_cuts

        self.raise_()
        self.activateWindow()

        # Read the cut list before touching the editor, so a malformed file
        # fails before anything has been discarded.
        try:
            cuts = parse_edl_cuts(path)
        except Exception as exc:
            QMessageBox.warning(
                self,
                title,
                self.tr("This EDL could not be read:\n\n%s") % exc,
            )
            return False

        if not cuts:
            QMessageBox.information(
                self,
                title,
                self.tr("This EDL contains no cut regions, so there is "
                        "nothing to apply."),
            )
            return False

        if not self._confirm_discard_changes(title):
            return False

        have_video = bool(self.frames) and self.index is not None

        if not have_video:
            choice = QMessageBox.question(
                self,
                self.tr("Locate video file"),
                self.tr(
                    "An EDL contains only a cut list, not a video.\n"
                    "It has to be applied to a recording that is already "
                    "open.\n\n"
                    "EDL: %s\n\n"
                    "Do you wish to select the video it applies to?"
                ) % os.path.basename(path),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if choice != QMessageBox.Yes:
                return False

            # Open the picker beside the EDL - a detector writes its output
            # next to the recording it analysed, so that is the likeliest
            # place to find it.
            start_dir = os.path.dirname(path)
            if not os.path.isdir(start_dir):
                start_dir = self._start_dir("open")

            source, _ = QFileDialog.getOpenFileName(
                self,
                self.tr("Locate video for EDL"),
                start_dir,
                video_open_filter(),
            )
            if not source:
                return False

            self._pending_after_load = lambda new_index: self._apply_edl(
                path, new_index, title)
            self.original_source = source
            self._load_file(source)
            return True

        self._apply_edl(path, self.index, title)
        return True

    def _apply_edl(self, path, index, title=None):
        """Map an EDL onto an index and make its kept ranges the selection."""
        from project.edl import load_edl, parse_edl_cuts
        if title is None:
            title = self.tr("Import EDL")

        # An EDL has no source reference, so nothing stops it being applied to
        # the wrong recording - and the result looks plausible rather than
        # broken.  A cut running past the end of the video is the one cheap
        # sign of that, so say so rather than silently clamping it.
        cuts = parse_edl_cuts(path)
        duration = index.seconds_of(index.frame_count - 1)
        overrun = max((end for _start, end in cuts), default=0.0) - duration
        if overrun > 1.0:
            choice = QMessageBox.question(
                self,
                title,
                self.tr(
                    "This EDL runs %(over)s seconds past the end of the "
                    "video.\n\nIt was probably made from a different "
                    "recording. Apply it anyway?"
                ) % {"over": decimal(overrun, 1)},
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if choice != QMessageBox.Yes:
                return False

        try:
            keep_ranges, _markers = load_edl(path, index)
        except Exception as exc:
            QMessageBox.warning(
                self,
                title,
                self.tr("This EDL could not be applied:\n\n%s") % exc,
            )
            return False

        if not keep_ranges:
            QMessageBox.information(
                self,
                title,
                self.tr("This EDL removes the whole recording, so there "
                        "would be nothing left to keep."),
            )
            return False

        # State both spans.  No check can be certain an EDL belongs to the
        # video it is applied to, so where certainty is impossible the next
        # best thing is to put the numbers in front of the user.
        last = max(end for _start, end in cuts)

        self.selection.ranges = list(keep_ranges)
        self.scenes.markers = []
        self._refresh_scenes_from_selection()
        self.goto_frame(keep_ranges[0][0])

        self.statusBar().showMessage(
            self.tr("EDL loaded: %(name)s - %(cuts)d cut regions to "
                    "%(last).1fs of a %(duration).1fs video")
            % {"name": os.path.basename(path), "cuts": len(cuts),
               "last": last, "duration": duration}
        )
        # Not _mark_saved(): the cuts have been imported onto the video but
        # nothing has been saved as a project yet, and current_project_path is
        # left alone so Ctrl+P still means "save a .vprj".
        return True

    def _write_edl(self, path, title):
        """Write the current kept ranges out as an EDL cut list."""
        from project.edl import save_edl

        if self.scenes.markers:
            # A sentence for one marker and one for several: German needs
            # "der 1 Marker" against "die 3 Marker", which a "marker(s)"
            # could not give.
            count = len(self.scenes.markers)
            if count == 1:
                question = self.tr(
                    "An EDL stores cut times only, so the marker in this "
                    "project will not be saved.\n\nContinue?")
            else:
                question = self.tr(
                    "An EDL stores cut times only, so the %(count)d markers "
                    "in this project will not be saved.\n\nContinue?") % {
                        "count": count}
            choice = QMessageBox.question(
                self,
                title,
                question,
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if choice != QMessageBox.Yes:
                return False

        try:
            save_edl(path, self.selection.ranges, self.index)
        except Exception as exc:
            QMessageBox.warning(
                self,
                title,
                self.tr("The EDL could not be written:\n\n%s") % exc,
            )
            return False

        self.statusBar().showMessage(
            self.tr("EDL saved: %s") % os.path.basename(path))
        return True
