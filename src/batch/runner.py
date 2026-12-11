"""Sequential processing of a batch of saved projects.

`process_job` does the work for one job and is Qt-free so it can be unit-tested
headlessly; `BatchRunner` is the QThread that walks the queue and turns each
step into Qt signals for the Batch Manager window.

Repair policy: the batch never silently Quick-Stream-Fixes and exports a file.
A QSF can shift cut points slightly (e.g. a few stray frames at the tail), so a
file that can't be exported as-is is left in a "needs review" state for the user
to open, repair and confirm the cuts via the Batch Manager's Edit button - it is
never cut unattended.
"""

import logging
import os

from PySide6.QtCore import QThread, Signal

from batch.job import (
    RUNNING, DONE, FAILED, CANCELLED, NEEDS_REVIEW,
    build_dest_path, container_to_fmt,
)
from addons.output_profiles import resolve_profile_noting
from export.exporter import export_ranges, ExportError, ExportCancelled
from media.frame_index import build_index_sync
# Either project format - Snipwright's own .swproj or a VideoReDo .vprj.
from project.formats import read_source_filename, load_project
from utils.winepath import resolve_source

log = logging.getLogger("snipwright.batch")


class JobError(Exception):
    """A job couldn't be completed; the message is shown against the job."""


class NeedsReview(Exception):
    """A job can't be exported as-is and needs the user to repair/confirm it
    (it is held rather than failed)."""


def _delete_quietly(path, sources=()):
    """Remove a failed job's output - never a recording it was made from.

    A destination can be a source: an export handed to the Batch Manager keeps
    the path it was given, and the exporter refuses to write over its own
    source - but that refusal is a failure, and the failure is cleaned up
    here.  Deleting "the output" then deleted the recording (code scan,
    2026-11-13; see utils/same_file.py).
    """
    from utils.same_file import any_same_file
    if any_same_file(path, sources):
        return
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def process_job(
        job,
        out_folder,
        modifier,
        config,
        taken=None,
        progress_cb=None,
        cancel_cb=None,
):
    """Process one BatchJob.  Sets job.source_path / job.dest_path and returns
    the export stats dict on success.

    Raises NeedsReview if the file needs repair before it can be cut (held, not
    failed), or JobError on any genuine failure.

    `config` supplies the output profiles, resolved per job by name.  `taken` is
    a set of output paths already claimed by earlier jobs in this batch, so two
    jobs never collide on the same name.
    """
    taken = taken if taken is not None else set()
    cancel_cb = cancel_cb or (lambda: False)

    # A Joiner list queued from the Joiner: several recordings, rendered and
    # joined by the Joiner's own renderer rather than cut from one source.
    from project.formats import is_queued_join
    if is_queued_join(job.vprj_path):
        return _process_join(job, out_folder, modifier, config, taken,
                             progress_cb, cancel_cb)

    # --- locate the recording the project refers to ----------------------- #
    embedded = read_source_filename(job.vprj_path)
    if not embedded:
        raise JobError("The project file has no source recording recorded.")

    source = resolve_source(embedded)
    if source is None:
        raise JobError(f"Source recording not found:\n{embedded}")
    job.source_path = source

    try:
        stats = _index_and_export(
            job, source, out_folder, modifier, config,
            taken, progress_cb, cancel_cb,
        )
    except ExportError as exc:
        # Clean up the unusable output the failed export may have produced.
        _delete_quietly(job.dest_path, (source, job.source_path))
        msg = str(exc)
        if "no readable video" in msg.lower():
            # Needs a Quick Stream Fix first - hold it for the user to repair
            # and confirm the cuts, rather than cutting it unattended.
            raise NeedsReview(
                "Needs repair before cutting - open Edit to run Quick Stream "
                "Fix and confirm the cuts, then it will process on the next run."
            )
        raise JobError(msg)

    # The export "succeeded", but if the audio still couldn't be made readable
    # (the rebuild from source failed for some reason), the file genuinely
    # needs a Quick Stream Fix - hold it for review rather than ship a file
    # with broken audio.  Normally the in-sync rebuild handles it and this is
    # not hit.
    if isinstance(stats, dict) and stats.get("audio_needs_repair"):
        _delete_quietly(job.dest_path, (source, job.source_path))
        raise NeedsReview(
            "Needs repair before cutting (its audio couldn't be rebuilt) - "
            "open Edit to run Quick Stream Fix and confirm the cuts, then it "
            "will process on the next run."
        )
    # The cut worked but the finishing re-encode didn't, so the file on disk is
    # in the source codec rather than the one the profile asked for.  Shipping
    # it as Done would quietly hand back an H.264 file where HEVC was wanted -
    # and in a batch nobody is watching, that goes unnoticed until someone
    # checks the file size months later.  Hold it instead.
    if isinstance(stats, dict) and stats.get("recode_failed"):
        _delete_quietly(job.dest_path, (source, job.source_path))
        raise NeedsReview(
            "The cut worked but the video couldn't be re-encoded, so the "
            "output wasn't in the format this profile asks for. Try again, "
            "or pick a profile that doesn't re-encode."
        )
    return stats


def _index_and_export(
        job, export_source, out_folder, modifier, config,
        taken, progress_cb, cancel_cb,
):
    """Index `export_source`, map the project's cuts onto it, and export it
    through the job's output profile (container, audio handling, aspect)."""
    if progress_cb:
        progress_cb({"phase": "index", "percent": 0})

    index = build_index_sync(export_source)

    data = load_project(job.vprj_path, index)
    keep_ranges = list(data.keep_ranges)
    # The project carries the user's chapter marks too.  Batch exports left
    # them behind while the Save Video dialog did not, so the same project
    # produced chapters one way and only scene joins the other.
    markers = list(getattr(data, "markers", None) or [])
    if not keep_ranges:
        raise JobError("The project has no kept segments to export.")

    if cancel_cb():
        raise JobError("Cancelled.")

    # The profile drives the container, audio and aspect.  Resolve by name so a
    # profile edited or deleted after queueing still falls back to something
    # usable rather than orphaning the job.
    profile, job.profile_note = resolve_profile_noting(config, job.profile_name)

    dest = getattr(job, "fixed_dest", None)
    if dest:
        # An adopted export carries the destination the user chose in the Save
        # Video dialog.  If it ever has to be re-run - after a crash, say - it
        # must land in the same place under the same name, not somewhere
        # derived from the batch output folder.
        os.makedirs(os.path.dirname(dest) or out_folder, exist_ok=True)
    else:
        # A per-job folder overrides the batch-wide one; the file name is still
        # derived and de-duplicated as usual.
        folder = getattr(job, "dest_folder", "") or out_folder
        dest = build_dest_path(
            folder, modifier, job.source_path,
            container_to_fmt(profile.container), taken,
        )
    job.dest_path = dest
    taken.add(dest)

    os.makedirs(out_folder, exist_ok=True)

    # Room for it?  A job that would fill the drive fails here with the
    # figures, and the batch carries on with the next - which may be going
    # to another drive, or be small enough to fit.
    from utils.free_space import save_check, describe
    try:
        est = index.estimated_bytes(keep_ranges,
                                    os.path.getsize(export_source))
    except Exception:
        est = 0
    short = save_check(est, dest, label="Batch")
    if short:
        raise JobError("Not enough free space: " + describe(short))

    return export_ranges(
        export_source,
        dest,
        keep_ranges,
        index,
        out_format=profile.container,
        markers=markers,
        progress_cb=progress_cb,
        cancel_cb=cancel_cb,
        rebuild_audio=True,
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


def _process_join(job, out_folder, modifier, config, taken,
                  progress_cb, cancel_cb):
    """Render a queued Joiner list through the Joiner's own renderer.

    The same JoinerRenderWorker that Create Video uses does the work, so a
    queued join produces the file Create Video would have. It is a QThread,
    but its run() is plain subprocess work with no event loop of its own, so
    it is called directly here, in the batch's thread, with its signals
    connected directly: its progress becomes the batch's, and the batch's
    Stop cancels it.
    """
    from PySide6.QtCore import Qt
    from export.joiner_render import JoinerRenderWorker
    from project.joiner import JoinerEntry, read_queued, queued_name_path

    try:
        entries, reencode_target = read_queued(job.vprj_path)
    except (OSError, ValueError) as exc:
        raise JobError(f"The queued join could not be read: {exc}")
    if not entries:
        raise JobError("The queued join has no scenes in it.")
    missing = [e.source for e in entries
               if e.kind != JoinerEntry.KIND_TITLE and not e.exists]
    if missing:
        raise JobError("Recordings in this join can't be found:\n"
                       + "\n".join(missing[:8]))

    name_path = queued_name_path(job.vprj_path)
    job.source_path = name_path
    profile, job.profile_note = resolve_profile_noting(config, job.profile_name)

    dest = getattr(job, "fixed_dest", None)
    if dest:
        os.makedirs(os.path.dirname(dest) or out_folder, exist_ok=True)
    else:
        folder = getattr(job, "dest_folder", "") or out_folder
        dest = build_dest_path(
            folder, modifier, name_path,
            container_to_fmt(profile.container), taken,
        )
    job.dest_path = dest
    taken.add(dest)
    os.makedirs(os.path.dirname(dest) or out_folder, exist_ok=True)

    from export.joiner_render import join_free_space_check
    from utils.free_space import describe
    short = join_free_space_check(entries, dest, profile, label="Batch join")
    if short:
        raise JobError("Not enough free space: " + describe(short))

    worker = JoinerRenderWorker(entries, dest, profile, reencode_target)
    outcome = {}

    def on_progress(percent, _label):
        if cancel_cb():
            worker.cancel()
        if progress_cb:
            progress_cb({"phase": "join", "percent": int(percent)})

    direct = Qt.ConnectionType.DirectConnection
    worker.progress.connect(on_progress, direct)
    worker.finished_ok.connect(lambda path: outcome.update(ok=path), direct)
    worker.failed.connect(lambda msg: outcome.update(error=msg), direct)

    if cancel_cb():
        raise JobError("Cancelled.")
    worker.run()

    if "ok" not in outcome:
        _delete_quietly(dest, [e.source for e in entries
                               if e.kind != JoinerEntry.KIND_TITLE])
        raise JobError(outcome.get("error") or "The join did not finish.")
    return dict(worker.stats or {})


# Statuses the runner re-attempts when Start is pressed.  DONE is skipped
# (already exported) and NEEDS_REVIEW is skipped (held until the user releases
# it via Edit).
_SKIP_STATUSES = (DONE, NEEDS_REVIEW)


class BatchRunner(QThread):
    """Walks the job list, processing one job at a time."""

    job_started = Signal(int)               # (index)
    job_progress = Signal(int, dict)        # (index, info)
    job_done = Signal(int, dict)            # (index, stats)
    job_failed = Signal(int, str)           # (index, message)
    job_held = Signal(int, str)             # (index, reason) - needs review
    # batch_finished(completed, failed, held, cancelled)
    batch_finished = Signal(int, int, int, bool)

    def __init__(self, jobs, out_folder, modifier, config, parent=None):
        super().__init__(parent)
        self._jobs = jobs
        self._out_folder = out_folder
        self._modifier = modifier
        self._config = config
        self._controller = parent    # the BatchController, for synchronous saves
        self._stop = False
        self._finish_current = False
        self._cursor = 0
        # Index of the job currently being processed (-1 when between jobs).
        # The dialog uses this to protect the running job from removal, and
        # note_removed() keeps it correct when earlier rows are deleted.
        self.current_index = -1

    def _persist_now(self):
        """Write the queue to disk immediately from this worker thread, so a
        terminal status survives even if the app closes before the queued
        job_done/job_failed signal reaches the main thread."""
        c = self._controller
        if c is not None:
            try:
                c.persist_now()
            except Exception:
                pass

    def note_removed(self, rows):
        """Tell the runner that ``rows`` have just been deleted from the shared
        job list, so its cursor still points at the same place.

        The runner walks the list by index, so removing an earlier row would
        otherwise make it skip the next job (everything shifts up by one).
        Rows at or after the cursor don't affect it.
        """
        before = sum(1 for r in rows if r < self._cursor)
        self._cursor -= before
        if self.current_index >= 0:
            self.current_index -= sum(
                1 for r in rows if r < self.current_index
            )

    def stop(self, after_current=False):
        """Stop the batch.  By default the running job is abandoned as soon as
        it notices; with ``after_current`` it is allowed to finish first and the
        queue stops before the next job starts."""
        if after_current:
            self._finish_current = True
        else:
            self._stop = True

    def run(self):
        taken = set()
        completed = 0
        failed = 0
        held = 0
        cancelled = False

        # Walk by index so jobs appended while running (queued on the fly) are
        # picked up rather than missed.  The cursor lives on self so that
        # note_removed() can adjust it if rows are deleted mid-run.
        self._cursor = 0
        while True:
            if self._stop:
                cancelled = True
                break
            # A graceful stop: the job that was running has finished, so pull up
            # before starting the next one.
            if self._finish_current:
                cancelled = True
                break
            if self._cursor >= len(self._jobs):
                break
            job = self._jobs[self._cursor]
            i = self._cursor + 1
            self._cursor += 1

            # An export handed over by the editor is already being written by
            # its own worker.  Processing it here would start a second encode
            # writing to the same output file, so it is left strictly alone -
            # not counted as completed either, since it hasn't finished yet.
            if job.externally_running:
                log.info(
                    "Skipping %s - already being exported by the editor.",
                    job.name,
                )
                continue

            if job.status in _SKIP_STATUSES:
                if job.status == DONE:
                    completed += 1
                elif job.status == NEEDS_REVIEW:
                    held += 1
                continue

            job.status = RUNNING
            job.percent = 0
            self.current_index = i - 1
            self.job_started.emit(i - 1)

            def _progress(info, _job=job):
                pct = info.get("percent")
                if isinstance(pct, (int, float)):
                    _job.percent = int(pct)
                _job.phase = info.get("phase", _job.phase)
                # Read current_index rather than a captured row number: the
                # queue can be reordered while a job runs (Send to End), and
                # current_index is kept in step where a closure would not be.
                self.job_progress.emit(self.current_index, info)

            try:
                stats = process_job(
                    job,
                    self._out_folder,
                    self._modifier,
                    self._config,
                    taken=taken,
                    progress_cb=_progress,
                    cancel_cb=lambda: self._stop,
                )
                if self._stop:
                    job.status = CANCELLED
                    cancelled = True
                    break
                job.status = DONE
                job.percent = 100
                completed += 1
                self._persist_now()
                self.job_done.emit(self.current_index,
                                   stats if isinstance(stats, dict) else {})
            except NeedsReview as exc:
                if self._stop:
                    job.status = CANCELLED
                    cancelled = True
                    break
                job.status = NEEDS_REVIEW
                job.message = str(exc)
                held += 1
                log.info("Batch job held for review: %s", job.name)
                self._persist_now()
                self.job_held.emit(self.current_index, str(exc))
            except JobError as exc:
                if self._stop:
                    job.status = CANCELLED
                    cancelled = True
                    break
                job.status = FAILED
                job.message = str(exc)
                failed += 1
                log.warning("Batch job failed: %s - %s", job.name, exc)
                self._persist_now()
                self.job_failed.emit(self.current_index, str(exc))
            except ExportCancelled:
                # Stopping the batch mid-export unwinds through here.  It is
                # not a failure: it used to be logged as "Batch job crashed"
                # with a traceback, which reads like something went wrong
                # when the user simply pressed stop.
                job.status = CANCELLED
                log.info("Batch job cancelled: %s", job.name)
                self._persist_now()

                if self._stop:
                    cancelled = True
                    break

                # Nobody asked to stop the queue, so only this job ends here -
                # halting the rest on one abort would strand the queue.
                continue
            except Exception as exc:    # never let one job kill the batch
                # An abort can also surface as a generic error from a killed
                # subprocess, so anything arriving after a stop is a
                # cancellation - the single-file export path already does this.
                if self._stop:
                    job.status = CANCELLED
                    cancelled = True
                    log.info("Batch job cancelled: %s", job.name)
                    self._persist_now()
                    break
                job.status = FAILED
                job.message = str(exc)
                failed += 1
                log.exception("Batch job crashed: %s", job.name)
                self._persist_now()
                self.job_failed.emit(self.current_index, str(exc))

        # Nothing is running any more, so nothing is protected from removal.
        self.current_index = -1
        self.batch_finished.emit(completed, failed, held, cancelled)
