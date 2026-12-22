DEFAULT_CONFIG = {

    "config_version": 1,

    # Batch Manager: where outputs go, the default output format for new jobs,
    # an optional output-name modifier, and the persisted job queue (so an
    # interrupted overnight batch survives closing the app).
    "batch": {
        "output_folder": "",
        "default_format": "ts",
        "modifier": "",
        "queue": [],
    },

    # Last main-window size, restored on the next launch.
    "window": {
        "width": 1400,
        "height": 900,
        "maximized": False,
    },

    "settings": {

        # How editing works, mirroring VideoReDo's two modes.  Applied when a
        # video is opened (as VideoReDo does), not retrospectively.
        #   "cut"   - the whole programme starts selected (green) and you cut
        #             the unwanted parts out of it.  VideoReDo's default, and
        #             ours, since that's what most people arrive expecting.
        #   "scene" - nothing starts selected (red) and you mark the parts you
        #             want to keep.
        "edit_mode": "cut",

        # Edit > Capture Frame: where the picture went last time ("file" or
        # "clipboard") and whether interlaced frames are deinterlaced.
        "capture_to": "file",
        "capture_deinterlace": True,
        # Edit > Set Reference Frame: docked above the scene list (True) or
        # in a floating window of its own.
        "reference_docked": True,

        "qsf_on_open": False,

        # Write the programme's title and description from the recording's
        # broadcast guide into a saved .mkv or .mp4 (2.19.0).
        "write_programme_details": True,

        "qsf_no_rewarn": False,

        # Delete cached frame indices and the QSF registry entry for a file
        # once it hasn't been used for this many days.  0 = keep forever.
        "cache_max_age_days": 30,

        # Delete remembered renamer matches (the TMDB/IMDb lookups) older than
        # this many days, purged at startup.  0 = keep forever (the default,
        # since renaming is usually one-and-done and the matches are worth
        # keeping; raise it above 0 if you re-process libraries and don't want
        # the cache growing indefinitely).
        "renamer_cache_max_age_days": 0,

        # Quick Stream Fix working copies are whole video files written to the
        # system temp folder, and nothing else clears them on Windows.  A week
        # is a compromise: long enough to come back to a recording you were
        # part-way through, short enough that a few gigabytes a session doesn't
        # accumulate forever.  Anything still in use - open in the editor, being
        # exported, or referenced by a queued batch job - is never touched.
        # Leftovers only, with the default Working copies choice below.
        "qsf_temp_max_age_days": 7,

        # What happens to a working copy once it has been used (2.20.15):
        # "after_save" deletes it as soon as a save has been made from it and
        # nothing else needs it, "days" keeps every copy until it reaches the
        # age above, "keep" never deletes one automatically.  Left empty here
        # on purpose: a setting saved before the choice existed is read by
        # utils.qsf_temp.cleanup_mode(), which turns an age of 0 (the old
        # "never") into "keep" and anything else into "after_save".
        "qsf_cleanup": "",

        # How often to ask GitHub whether a newer release exists: "off",
        # "daily", "weekly" or "monthly".  Off by default - nothing contacts
        # anything unless the user asks it to.  "last_update_check" is the unix
        # time of the last look, and "skipped_version" a release the user chose
        # not to be reminded about again.
        "update_check": "off",
        "last_update_check": 0,
        "skipped_version": "",

        # Delete log files older than this many days at startup.  0 = keep
        # forever.
        "log_max_age_days": 30,

        # Keep at most this many of the most recent log files (per family -
        # editor and watcher are counted separately).  0 = keep every file.
        # Pruned at startup along with the age limit above; either limit can be
        # off independently.
        "log_max_files": 30,

        # Verbose logging: capture smartcut's own (very chatty) output into the
        # log, for deep debugging.  Off by default to keep logs readable.
        "verbose_logging": False,

        # After an audio rebuild, cross-check that the rebuilt sound still lines
        # up with the source at the first cut and log the measured offset.  Adds
        # a couple of seconds to an export (it decodes two short audio windows),
        # so it's off by default; turn it on while testing a new recording to
        # confirm sync without trusting your ears alone.
        "verify_audio_sync": False,

        # Show picture type (I/P/B) on frames: "none", "thumbnails", "preview"
        # or "both".
        "frame_type_display": "none",
        "theme": "modern-system",   # "system" | "light" | "dark" | "modern-system" | "modern-light" | "modern-dark"
                                    # - new installs only; an upgrade keeps "system" (config/loader.py)
        "language": "en",           # UI language code; "en" is the built-in default

        # Playback audio volume, 0-100.  Audio plays only during real-time
        # playback (not while frame-stepping or jumping).
        "volume": 80,

        # Settings > Sound.  A/V sync trim, in milliseconds: positive makes
        # the sound earlier against the picture, negative later.  On top of
        # it, allow_output_delay holds the picture back by the sound
        # device's own delay as the sound server reports it (Linux).
        "audio_latency_ms": 0,
        "allow_output_delay": True,

        # Show hover tooltips on the transport buttons and time boxes.  Handy
        # while you're learning the controls; turn off once they're second
        # nature and you don't want hints popping up.  Read once at startup.
        "show_tooltips": True,
        # Right-click "Play across join" in the scene list - off by default.
        "play_across_join": False,
        # Ask before a scene marked to an edge of the recording replaces
        # scenes (Mark In paired with the end, Mark Out with the start).
        "confirm_edge_scene": True,

        # The Charms bar: VideoReDo's column of large buttons down the right
        # edge.  Off by default, and when off it takes no space at all.  Ten
        # slots, each {"function": <key in ui/charms.py FUNCTIONS, or "" for
        # none>, "label": <text, or "" for the function's own name>}.
        # The first four are VideoReDo's own defaults where Snipwright has the
        # same thing (its Save Joiner is Create Joined Video here); its two
        # DVD slots have no counterpart, so they take the two things most
        # often reached for after an edit.  The last four are left empty.
        "show_charms": False,
        "charms": [
            {"function": "open_video", "label": ""},
            {"function": "save_video", "label": ""},
            {"function": "add_to_joiner", "label": ""},
            {"function": "create_joiner", "label": ""},
            {"function": "batch_manager", "label": ""},
            {"function": "detect_commercials", "label": ""},
            {"function": "", "label": ""},
            {"function": "", "label": ""},
            {"function": "", "label": ""},
            {"function": "", "label": ""},
        ],

        # A desktop notification when the Batch Manager's queue runs out or
        # a requested stop completes.
        "notify_batch_done": True,

        # The thumbnail strip under the preview (View > Show Thumbnails).
        "show_thumbnails": True,
        # The sound waveform under the thumbnails (View > Show Sound
        # Waveform); hidden with them whatever this says.
        "show_waveform": True,
        # View > Thumbnail Interval: seconds between thumbnails, 0 for every
        # frame.  View > Thumbnail Spacing: pixels between them (0, 2, 4).
        # View > Waveform Colour (#rrggbb) and View > Waveform Scale
        # ("db" or "linear").
        "waveform_colour": "#b8c4d0",
        "waveform_scale": "db",
        "thumbnail_interval": 0,
        "thumbnail_spacing": 4,

        # How far the skip buttons and their keyboard shortcuts move, in
        # seconds.  "small" is keyboard-only; "medium" and "large" are the two
        # pairs of skip buttons either side of the frame-step controls.
        "jump_small_seconds": 10,
        "jump_medium_seconds": 30,
        "jump_large_seconds": 120,

    },

    "paths": {

        # Each "*_mode" is either "last" (remember the last folder used) or
        # "fixed" (always start in the matching "*_folder").  The "last_*"
        # values store the most recently used folder when in "last" mode.

        "open_mode": "last",
        "open_folder": "",
        "last_open": "",

        "export_mode": "last",
        "export_folder": "",
        "last_export": "",

        "project_mode": "last",
        "project_folder": "",
        "last_project": "",

        # Edit > Capture Frame's folder, the same way.
        "capture_mode": "last",
        "capture_folder": "",
        "last_capture": "",

        # The format Save Project writes: "swproj" (Snipwright's own) or
        # "vprj" (VideoReDo's). This default is what a NEW installation gets;
        # an existing settings file without the key is given "vprj" by
        # config/loader.py, so an upgrade never changes format underneath
        # someone.
        "project_format": "swproj",

        # Folders offered as one-click destinations in the Save Video dialog,
        # for people who keep different series on different drives.  A plain
        # list of paths, in the order the user arranged them.
        "favourite_folders": [],

        # Where per-day log files are written.  Empty means use the default
        # location (the app config directory).
        "log_folder": "",

        # Comskip integration: the comskip executable and its .ini config.
        # Empty means "not configured" - the Detect Commercials action will
        # prompt the user to set these in Settings.
        "comskip_binary": "",
        "comskip_ini": "",
        # When set, the Watcher (and manual "Detect Commercials") pick a
        # per-channel Comskip .ini named Comskip_<name>.ini beside comskip_ini,
        # matched against the recording's filename.  Only useful when the
        # recorder writes the channel into the filename (e.g. Tvheadend's $c).
        "comskip_ini_by_channel": False,

        # mkvmerge (mkvtoolnix): used to mux MKV exports so the broadcast LATM
        # AAC is repackaged into native A_AAC (widely compatible) rather than
        # the generic A_MS/ACM wrapper ffmpeg falls back to.  Empty means "auto"
        # - use whatever's found on PATH; set a path here to point at a specific
        # mkvmerge.
        "mkvmerge_binary": "",

        # ffmpeg / ffprobe: the workhorses behind export, join and stream
        # probing.  Empty means "auto" - use whatever's found on PATH; set a
        # path here (Settings > External tools) to point at a specific build.
        # A configured build's folder is prepended to PATH at startup.
        "ffmpeg_binary": "",
        "ffprobe_binary": "",

    },

    "shortcuts": {

        "scene_toggle": "A",

        "detect_commercials": "Ctrl+A",

        "scene_previous": "F5",

        "scene_next": "F6",

        "mark_in": "F3",

        "mark_out": "F4",

        "commit_selection": "Insert",

        "add_unselected": "Ctrl+Insert",

        # Cut Mode's operations.  Available in either mode - the mode only
        # decides which pair the on-screen buttons show.
        "cut_selection": "Ctrl+X",

        "trim_unselected": "Ctrl+T",

        # Swap kept and dropped everywhere (Edit > Invert Selection, the
        # Invert button above Remove) - VideoReDo's Invert All Cuts.
        "invert_selection": "Ctrl+I",

        "select_all": "Ctrl+Shift+A",

        "clear_all_scenes": "Shift+Insert",

        "goto_selection_start": "S",

        "goto_selection_end": "E",

        "clear_selection": "Delete",

        "undo": "Ctrl+Z",

        "redo": "Ctrl+Y",

        "play_pause": "Space",

        "frame_left": "Left",

        "frame_right": "Right",

        "jump_back_10": "Ctrl+Shift+Left",
        "jump_forward_10": "Ctrl+Shift+Right",

        # The jump shortcut names keep their original distances (10/30/120)
        # whatever "jump_small/medium/large_seconds" is set to - renaming them
        # would break every existing config.  Read them as short/medium/long.
        "jump_back_30": "Ctrl+Left",
        "jump_forward_30": "Ctrl+Right",

        "jump_back_120": "Shift+Left",
        "jump_forward_120": "Shift+Right",

        # Previous / next I-frame (keyframe) - the Avidemux habit.  Not
        # needed for cutting, which works on any frame, but handy for finding
        # your way.  Up/Down still move through the scene list's rows when it
        # has the focus - which only Tab gives it; a click hands the focus
        # back to the editor.
        "jump_previous_iframe": "Up",
        "jump_next_iframe": "Down",

        "jump_start": "Home",

        "jump_end": "End",

        "goto_timecode": "Ctrl+G",

        "show_program_info": "Ctrl+L",

        "open_video": "Ctrl+O",
        "save_video": "Ctrl+S",
        "close_video": "Ctrl+F4",

        "open_project": "Ctrl+Shift+O",
        "save_project": "Ctrl+P",
        "save_project_as": "Ctrl+Shift+P",

        "queue_to_batch": "Ctrl+B",

        # The whole window full screen, and back (View > Full Screen).
        "full_screen": "F11",

        # Widen or narrow the thumbnails' interval (View > Thumbnail
        # Interval) - VideoReDo's keys for its thumbnail zoom.
        "thumbnails_zoom_out": "F7",
        "thumbnails_zoom_in": "F8",

        # Save the frame on screen as a picture (Edit > Capture Frame),
        # VideoReDo's key for it.
        "capture_frame": "Ctrl+C",

        # Hold the frame on screen to match against (Edit > Set Reference
        # Frame) - Avidemux's key for saving a still, which is how its users
        # do the same job.
        "set_reference_frame": "Ctrl+E",

        # Plays across the selected join; only when the setting is on.
        # Unassigned by default - give it a key here to use one.
        "play_across_join": "",

    }

}