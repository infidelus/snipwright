"""Output profiles in a file of their own: Manage Profiles' Export and Import.

For a backup, or for taking profiles to another computer without copying the
whole configuration.  The file is JSON:

    {"format": "snipwright-profiles", "version": 1,
     "snipwright": "2.20.5", "profiles": [ {...}, ... ]}

with each profile as OutputProfile.to_dict() writes it.  Reading only insists
on the "profiles" list, so a copy of config.json from another computer can be
imported too.

Free of any window: the dialog decides what to ask and show.
"""

import json
import os
import re

from addons.output_profiles import (
    ASPECT_MODES,
    CROP_MODES,
    DOWNMIX_MODES,
    LEVEL_MODES,
    RESIZE_SOURCE,
    OutputProfile,
    default_profiles,
)
from config.loader import write_json_atomic
from version import VERSION

FILE_FORMAT = "snipwright-profiles"
FILE_VERSION = 1

# What a profile may say in each field that names a choice.  OutputProfile
# turns most unknown values into a default without a word, which is right for
# its own saved settings, but in a file from elsewhere it would make a profile
# that does something other than its name says - so such an entry is left out
# and named instead.  A missing field is fine: files written before a setting
# existed do not have it.
_CHOICES = {
    "container": ("match", "mkv", "mp4"),
    "video": ("copy", "hevc"),
    "audio": ("copy", "aac", "none"),
    "aspect": ASPECT_MODES,
    "crop_mode": CROP_MODES,
    "downmix": DOWNMIX_MODES,
    "level_mode": LEVEL_MODES,
}


class ProfileFileError(Exception):
    """The file holds no profiles Snipwright can read."""


class ImportResult:
    """What add_profiles() did, by profile name."""

    def __init__(self):
        self.added = []             # names as they now stand in the list
        self.renamed = []           # (name in the file, name given)
        self.already_there = []     # identical to one in the list
        self.unusable = []          # not something Snipwright can do
        self.folder_cleared = []    # default directory not on this computer


def own_profiles(profiles):
    """The profiles worth exporting: every installation has the built-ins."""
    return [p for p in profiles if not p.builtin]


def write_profiles(path, profiles):
    """Write `profiles` to `path`.  Raises OSError if it cannot."""
    write_json_atomic(path, {
        "format": FILE_FORMAT,
        "version": FILE_VERSION,
        "snipwright": VERSION,
        "profiles": [p.to_dict() for p in profiles],
    })


def read_profiles(path):
    """The raw profile entries in the file at `path`.

    Raises OSError if it cannot be opened and ProfileFileError if it is not a
    profiles file.
    """
    try:
        # utf-8-sig: Windows Notepad may put a byte-order mark on a file that
        # was opened there and saved.
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (ValueError, RecursionError) as exc:     # bad JSON or bad UTF-8
        raise ProfileFileError(str(exc)) from exc
    entries = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ProfileFileError("no list of profiles in it")
    return entries


def _usable(entry):
    """`entry` as an OutputProfile, or None if Snipwright cannot do it."""
    if not isinstance(entry, dict):
        return None
    name = entry.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    for field, allowed in _CHOICES.items():
        if field in entry and entry[field] not in allowed:
            return None
    if not isinstance(entry.get("output_dir", ""), str):
        return None
    try:
        profile = OutputProfile.from_dict(entry)
    except Exception:
        return None
    if profile.audio_bitrate < 0 or min(profile.crop) < 0:
        return None
    profile.name = name.strip()
    # Never built-in, whatever the file says: that would make a profile the
    # user can neither edit nor delete.
    profile.builtin = False
    return profile


def _settings(profile):
    """What a profile does, for telling whether two are the same.  The star
    and tick are how the list is arranged, not part of it.

    Settings that are switched off are left out too: they keep a value nobody
    can see, and the editor does not always hand it back as it was.  Merely
    renaming a profile there turns the unused loudness figure from -23 into
    0, so the file it came from no longer matched it and was imported again
    (2026-12-21).
    """
    d = profile.to_dict()
    unused = ["favourite", "enabled", "builtin"]
    if profile.audio == "none":
        unused += ["audio_bitrate", "audio_sync_ms", "downmix", "level_mode",
                   "level_value"]
    else:
        if profile.level_mode not in ("normalise", "gain"):
            unused.append("level_value")
        # Folding down and loudness encode the sound as AAC as well.
        if (profile.audio != "aac" and profile.downmix == "keep"
                and profile.level_mode == "none"):
            unused.append("audio_bitrate")
    if profile.crop_mode != "fixed":
        unused.append("crop")
    if (profile.video != "hevc" and profile.crop_mode == "none"
            and profile.resize == RESIZE_SOURCE):
        unused += ["preset", "crf", "gop_seconds"]
    for key in unused:
        del d[key]
    return d


def _in_list(profile, known):
    """Whether `known` holds this profile, under its own name or the numbered
    one an earlier import gave it."""
    def is_same(have):
        if {**have, "name": ""} != {**_settings(profile), "name": ""}:
            return False
        rest = have["name"][len(profile.name):]
        return have["name"].startswith(profile.name) and (
            not rest or re.fullmatch(r" \(\d+\)", rest) is not None)
    return any(is_same(have) for have in known)


def _free_name(name, taken):
    """`name`, or "name (2)", "name (3)"... when it is taken."""
    if name not in taken:
        return name
    n = 2
    while f"{name} ({n})" in taken:
        n += 1
    return f"{name} ({n})"


def add_profiles(profiles, entries):
    """Add the usable `entries` to the end of the `profiles` list.

    Nothing already in the list is changed or replaced.  Importing the same
    file twice adds nothing the second time.
    """
    result = ImportResult()
    stock = {p.name for p in default_profiles()}
    # What has been brought in before, including under a "(2)" name.
    known = [_settings(p) for p in profiles]
    for entry in entries:
        # The built-in three, from a copied config.json.
        if (isinstance(entry, dict) and entry.get("builtin") is True
                and entry.get("name") in stock):
            continue
        profile = _usable(entry)
        if profile is None:
            name = entry.get("name") if isinstance(entry, dict) else None
            result.unusable.append(
                name.strip() if isinstance(name, str) else "")
            continue
        wanted = profile.name
        # Asked before the folder is cleared as well as after, so restoring a
        # backup while a network drive is away does not add everything again.
        there = _in_list(profile, known)
        # A folder from the other computer.  Kept, every save with this
        # profile would head for somewhere that is not there.
        cleared = bool(profile.output_dir
                       and not os.path.isdir(profile.output_dir))
        if cleared:
            profile.output_dir = ""
        if there or _in_list(profile, known):
            result.already_there.append(wanted)
            continue
        profile.name = _free_name(wanted, {p.name for p in profiles})
        if profile.name != wanted:
            result.renamed.append((wanted, profile.name))
        if cleared:
            result.folder_cleared.append(profile.name)
        profiles.append(profile)
        known.append(_settings(profile))
        result.added.append(profile.name)
    return result
