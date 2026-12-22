"""Give a renamed .mkv the title of the episode or film it now carries.

Snipwright writes the programme's title into a saved .mkv from the broadcast
guide in the recording - but the guide names the SERIES, not the episode
("The Dukes of Hazzard"), and the episode's name and number are not in the
recording at all.  The TV Renamer is where they become known, from TMDB, so
it sets the title there: the file's new name without its extension, e.g.
"The Dukes of Hazzard - S04E16 - Shine on Hazzard Moon".

Two more things are tidied while the file is open, both from the same
request (2026-12-16):

- A global TITLE tag is removed.  Players read the segment title AND that
  tag, and mpv shows both joined - "The Dukes of Hazzard / The Dukes of
  Hazzard" - so one title, in the segment, is the whole of it.
- The broadcaster's own episode number at the end of the description
  ("... felony theft. S4 Ep14") is dropped.  It follows the broadcaster's
  numbering, which need not be TMDB's - that one said 14 of an episode TMDB
  and Tvheadend both call 16 - and the right number is now in the title.

mkvpropedit edits the file in place; nothing is remuxed, so it takes a
moment even on a network share.  Everything else in the file - streams,
chapters, track tags, attachments - is left as it is.  An .mp4 is left alone:
changing its title would mean writing the whole file again.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET

log = logging.getLogger("snipwright")

# Keep a console window from flashing up for every file on Windows, when the
# stand-alone tool runs this outside Snipwright (which patches it globally).
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# "S4 Ep14", "S04 Ep 14", "S4 Ep14." at the very end of a description,
# optionally in brackets.  Only the end: the same words in the middle of a
# sentence are the programme's, not a numbering note.
_TRAILING_SE = re.compile(
    r"\s*[\[(]?\bS\d{1,2}\s*,?\s*Ep\.?\s*\d{1,3}\b[\])]?\.?\s*$", re.I)

# Targets that make a tag belong to a track, chapter, edition or attachment
# rather than to the whole file.
_UID_TARGETS = ("TrackUID", "EditionUID", "ChapterUID", "AttachmentUID")


def tidy_description(text):
    """The description without a broadcaster's trailing "S4 Ep14"."""
    if not text:
        return text
    return _TRAILING_SE.sub("", text).rstrip()


# Programs set by use_mkvtoolnix_in() - the stand-alone retitling tool lets
# its user point at an MKVToolNix folder, and that choice must win.
_chosen = {}


def use_mkvtoolnix_in(folder):
    """Use the MKVToolNix programs in ``folder``.  True if all three of
    mkvmerge, mkvpropedit and mkvextract are there."""
    exe = ".exe" if os.name == "nt" else ""
    found = {}
    for name in ("mkvmerge", "mkvpropedit", "mkvextract"):
        path = os.path.join(folder, name + exe)
        if not os.path.isfile(path):
            return False
        found[name] = path
    _chosen.clear()
    _chosen.update(found)
    return True


def _tool(name):
    """An MKVToolNix program: one chosen with use_mkvtoolnix_in(), else from
    beside the mkvmerge Snipwright uses, else on PATH."""
    if name in _chosen:
        return _chosen[name]
    try:
        from export.exporter import _mkvmerge_exe
        merge = _mkvmerge_exe()
    except Exception:
        merge = None
    if merge:
        exe = name + (".exe" if merge.lower().endswith(".exe") else "")
        beside = os.path.join(os.path.dirname(merge), exe)
        if os.path.isfile(beside):
            return beside
    return shutil.which(name)


def _global_tags(path, extract):
    """The file's global tags as a list of <Tag> elements, or None if they
    could not be read.  An empty list means the file has none."""
    fd, xml_path = tempfile.mkstemp(prefix="snipwright-tags-", suffix=".xml")
    os.close(fd)
    try:
        proc = subprocess.run([extract, path, "tags", xml_path],
                              capture_output=True, text=True,
                              creationflags=_NO_WINDOW)
        if proc.returncode not in (0, 1):
            log.warning("renamer: could not read the tags of %s: %s", path,
                        ((proc.stdout or "") + (proc.stderr or "")).strip()[:300])
            return None
        if os.path.getsize(xml_path) == 0:
            return []
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError) as exc:
        log.warning("renamer: could not read the tags of %s: %s", path, exc)
        return None
    finally:
        try:
            os.remove(xml_path)
        except OSError:
            pass
    tags = []
    for tag in root.findall("Tag"):
        targets = tag.find("Targets")
        if targets is not None and any(
                targets.find(uid) is not None for uid in _UID_TARGETS):
            continue                  # a track's own tags - not ours to touch
        tags.append(tag)
    return tags


def current_title(path):
    """The file's segment title ("" for none), or None if it can't be read."""
    merge = _tool("mkvmerge")
    if not merge:
        return None
    try:
        proc = subprocess.run([merge, "-J", path], capture_output=True,
                              text=True, creationflags=_NO_WINDOW)
        info = json.loads(proc.stdout or "{}")
    except (OSError, ValueError):
        return None
    container = info.get("container") or {}
    if not container.get("recognized"):
        return None
    return (container.get("properties") or {}).get("title", "")


def set_title(path, title, dry_run=False, changes=None):
    """Set ``path``'s title to ``title`` and tidy its global tags.

    Returns None on success, or the reason it was not done, in English for
    the log.  Never raises for an ordinary failure: a title that could not be
    set must not stop a rename that has already happened.

    ``changes``, if a list, receives a plain description of each change, in
    English; with ``dry_run`` nothing is written, so a caller can show what
    would happen first.  A file that already has the title and nothing to
    tidy is not opened for writing at all.
    """
    if changes is None:
        changes = []
    if not path.lower().endswith(".mkv"):
        return "not a Matroska file"
    prop = _tool("mkvpropedit")
    if not prop:
        return "mkvpropedit (part of MKVToolNix) was not found"
    args = [prop, path]
    old = current_title(path)
    if old is None:
        return "MKVToolNix could not read it"
    if old != title:
        args += ["--edit", "info", "--set", "title=" + title]
        changes.append('title "%s" -> "%s"' % (old or "", title))

    tags_xml = None
    extract = _tool("mkvextract")
    tags = _global_tags(path, extract) if extract else None
    if tags:
        changed = False
        for tag in tags:
            for simple in list(tag.findall("Simple")):
                name = (simple.findtext("Name") or "").upper()
                if name == "TITLE":
                    tag.remove(simple)
                    changed = True
                    changes.append("second title tag removed")
                elif name in ("DESCRIPTION", "SYNOPSIS", "COMMENT"):
                    node = simple.find("String")
                    if node is not None and node.text:
                        tidy = tidy_description(node.text)
                        if tidy != node.text:
                            changes.append('"%s" taken off the description'
                                           % node.text[len(tidy):].strip())
                            node.text = tidy
                            changed = True
        kept = [t for t in tags if t.find("Simple") is not None]
        if changed and not dry_run:
            if kept:
                root = ET.Element("Tags")
                root.extend(kept)
                fd, tags_xml = tempfile.mkstemp(prefix="snipwright-tags-",
                                                suffix=".xml")
                os.close(fd)
                ET.ElementTree(root).write(tags_xml, encoding="UTF-8",
                                           xml_declaration=True)
                args += ["--tags", "global:" + tags_xml]
            else:
                args += ["--tags", "global:"]       # nothing left: remove them
    if dry_run or len(args) == 2:
        return None
    try:
        proc = subprocess.run(args, capture_output=True, text=True,
                              creationflags=_NO_WINDOW)
    except OSError as exc:
        return "mkvpropedit could not run: %s" % exc
    finally:
        if tags_xml:
            try:
                os.remove(tags_xml)
            except OSError:
                pass
    # mkvpropedit exits 1 for warnings, with the change made.
    if proc.returncode not in (0, 1):
        return "mkvpropedit failed (rc=%s): %s" % (
            proc.returncode,
            ((proc.stdout or "") + (proc.stderr or "")).strip()[:300])
    return None


def retitle_renamed(jobs):
    """After a renamer's moves: give each renamed .mkv its new name as title.

    ``jobs`` are the renamer's ``(row, target)`` pairs; only rows that ended
    "done" are touched, so a file skipped because its target exists keeps
    the title it had.  Each outcome goes to the log.  Shared by the TV and
    Film Renamers, so both behave the same.
    """
    for row, _target in jobs:
        if getattr(row, "status", None) != "done":
            continue
        if not row.path.lower().endswith(".mkv"):
            continue
        title = os.path.splitext(os.path.basename(row.path))[0]
        why = set_title(row.path, title)
        if why:
            log.warning("renamer: title not set in %s: %s", row.path, why)
        else:
            log.info("renamer: title set to \"%s\"", title)
