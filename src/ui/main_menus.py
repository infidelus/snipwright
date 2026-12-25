"""The main window's menu bar.

build_menu() makes every menu - File, Edit, Joiner, Tools, View and Help -
and is run again by Settings when the keyboard shortcuts change, after the
bar is cleared.  With it are the helpers that fill menus as they open: Open
Recent and its list, the Select Stream lists, and the thumbnail interval
labels and ticks.  What each entry does stays with the code it belongs to;
the menus only connect to it.

MainWindow takes these methods on from MenuActions, so they work on the
window's own state - self.config, self.audio, self.thumbnail_bar and the
rest - exactly as when they were written in main.py.  This module imports
nothing from main.py.

Translation: lupdate files these strings under the MenuActions context.
PySide6 looks a translation up under the window's own class first and then
under each class it inherits from, so they are found at run time.
"""

import os

from PySide6.QtGui import QActionGroup

from config.loader import save_config
from version import APP_NAME


class MenuActions:
    """The menu bar and the menus filled as they open, for MainWindow to
    inherit."""

    # ---------------------------------------------------------------- #
    # Building the menu bar
    # ---------------------------------------------------------------- #

    def _menu_label(self, text, action_key):
        """Append the configured keyboard shortcut as a right-aligned hint.

        The shortcut is actually handled in keyPressEvent (so it stays driven
        by the user-editable config); this only shows the hint in the menu so
        the two never drift apart.
        """
        sc = (
            self.config
            .get("shortcuts", {})
            .get(action_key, "")
        )
        return f"{text}\t{sc}" if sc else text

    def build_menu(self):

        menu = (
            self.menuBar()
            .addMenu(
                self.tr("File")
            )
        )

        open_action = menu.addAction(
            self._menu_label(self.tr("Open Video"), "open_video")
        )
        open_action.triggered.connect(self.open_video)

        recent_menu = menu.addMenu(self.tr("Open Recent"))
        self._populate_recent_menu(recent_menu)
        menu.aboutToShow.connect(
            lambda rm=recent_menu: self._populate_recent_menu(rm)
        )

        export_action = menu.addAction(
            self._menu_label(self.tr("Save Video…"), "save_video")
        )
        export_action.triggered.connect(self.export_video)

        close_action = menu.addAction(
            self._menu_label(self.tr("Close Video"), "close_video")
        )
        close_action.triggered.connect(self.close_video)

        menu.addSeparator()

        open_project_action = menu.addAction(
            self._menu_label(self.tr("Open Project…"), "open_project")
        )
        open_project_action.triggered.connect(self.open_project)

        save_project_action = menu.addAction(
            self._menu_label(self.tr("Save Project"), "save_project")
        )
        save_project_action.triggered.connect(self.save_project)

        save_project_as_action = menu.addAction(
            self._menu_label(self.tr("Save Project As…"), "save_project_as")
        )
        save_project_as_action.triggered.connect(self.save_project_as)

        menu.addSeparator()

        queue_batch_action = menu.addAction(
            self._menu_label(self.tr("Queue to Batch"), "queue_to_batch")
        )
        queue_batch_action.triggered.connect(self.queue_to_batch)

        menu.addSeparator()

        exit_action = menu.addAction(self.tr("Exit"))
        exit_action.triggered.connect(self.close)

        edit_menu = (
            self.menuBar()
            .addMenu(
                self.tr("Edit")
            )
        )

        # Capture Frame, as in VideoReDo's Edit menu.
        capture_action = edit_menu.addAction(
            self._menu_label(self.tr("Capture Frame\u2026"), "capture_frame")
        )
        capture_action.triggered.connect(self.capture_frame)
        # A picture to match against - for finding where a programme picks
        # up again after the bit some channels repeat after an advert break.
        reference_action = edit_menu.addAction(
            self._menu_label(self.tr("Set Reference Frame"),
                             "set_reference_frame")
        )
        reference_action.triggered.connect(self.set_reference_frame)
        edit_menu.addSeparator()

        mark_in_action = edit_menu.addAction(
            self._menu_label(self.tr("Mark In"), "mark_in")
        )
        mark_in_action.triggered.connect(self.mark_in)

        mark_out_action = edit_menu.addAction(
            self._menu_label(self.tr("Mark Out"), "mark_out")
        )
        mark_out_action.triggered.connect(self.mark_out)

        edit_menu.addSeparator()

        add_selection_action = edit_menu.addAction(
            self._menu_label(self.tr("Add Selection"), "commit_selection")
        )
        add_selection_action.triggered.connect(self.commit_selection)

        add_unselected_action = edit_menu.addAction(
            self._menu_label(self.tr("Add Unselected"), "add_unselected")
        )
        add_unselected_action.triggered.connect(self.add_unselected)

        cut_selection_action = edit_menu.addAction(
            self._menu_label(self.tr("Cut Selection"), "cut_selection")
        )
        cut_selection_action.triggered.connect(self.cut_selection)

        trim_unselected_action = edit_menu.addAction(
            self._menu_label(self.tr("Trim Unselected"), "trim_unselected")
        )
        trim_unselected_action.triggered.connect(self.trim_unselected)

        invert_action = edit_menu.addAction(
            self._menu_label(self.tr("Invert Selection"), "invert_selection")
        )
        invert_action.triggered.connect(self.invert_selection)

        select_all_action = edit_menu.addAction(
            self._menu_label(self.tr("Select All"), "select_all")
        )
        select_all_action.triggered.connect(self.select_all)

        clear_all_action = edit_menu.addAction(
            self._menu_label(self.tr("Clear All Scenes"), "clear_all_scenes")
        )
        clear_all_action.triggered.connect(self.clear_all_scenes)

        edit_menu.addSeparator()

        goto_start_action = edit_menu.addAction(
            self._menu_label(self.tr("Previous Scene Start"), "goto_selection_start")
        )
        goto_start_action.triggered.connect(self.goto_selection_start)

        goto_end_action = edit_menu.addAction(
            self._menu_label(self.tr("Next Scene End"), "goto_selection_end")
        )
        goto_end_action.triggered.connect(self.goto_selection_end)

        joiner_menu = (
            self.menuBar()
            .addMenu(
                self.tr("Joiner")
            )
        )

        add_to_joiner_action = joiner_menu.addAction(
            self.tr("Add Current Project To Joiner List")
        )
        add_to_joiner_action.triggered.connect(self.add_current_to_joiner)

        edit_joiner_action = joiner_menu.addAction(
            self.tr("Edit Joiner List…")
        )
        edit_joiner_action.triggered.connect(self.edit_joiner_list)

        create_joiner_action = joiner_menu.addAction(
            self.tr("Create Video From Joiner List…")
        )
        create_joiner_action.triggered.connect(self.create_joiner_video)

        queue_joiner_action = joiner_menu.addAction(
            self.tr("Queue Joiner List to Batch")
        )
        queue_joiner_action.triggered.connect(self.queue_joiner_to_batch)

        tools_menu = (
            self.menuBar()
            .addMenu(
                self.tr("Tools")
            )
        )

        # Select Stream, as in VideoReDo: which audio track plays while
        # editing, so a second or audio-description track can be heard and
        # checked.  Filled each time it opens, from the loaded file.
        stream_menu = tools_menu.addMenu(self.tr("Select Stream"))
        self._video_stream_menu = stream_menu.addMenu(self.tr("Video Streams"))
        self._audio_stream_menu = stream_menu.addMenu(self.tr("Audio Streams"))
        stream_menu.aboutToShow.connect(self._fill_stream_menus)
        tools_menu.addSeparator()

        qsf_action = (
            tools_menu
            .addAction(
                self.tr("Quick Stream Fix…")
            )
        )

        qsf_action.triggered.connect(
            self.quick_stream_fix
        )

        detect_action = (
            tools_menu
            .addAction(
                self._menu_label(self.tr("Detect Commercials\u2026"), "detect_commercials")
            )
        )

        detect_action.triggered.connect(
            self.detect_commercials
        )

        batch_action = (
            tools_menu
            .addAction(
                self.tr("Batch Manager…")
            )
        )

        batch_action.triggered.connect(
            self.open_batch_manager
        )

        profiles_action = (
            tools_menu
            .addAction(
                self.tr("Manage Profiles…")
            )
        )

        profiles_action.triggered.connect(
            self.open_profile_manager
        )

        tools_menu.addSeparator()

        info_action = (
            tools_menu
            .addAction(
                self._menu_label(
                    self.tr("Show Video Programme Info"),
                    "show_program_info",
                )
            )
        )

        info_action.triggered.connect(
            self.show_program_info
        )

        trim_copy_action = (
            tools_menu
            .addAction(
                self.tr("Trim and Copy Source File…")
            )
        )

        trim_copy_action.triggered.connect(
            self.show_trim_copy
        )

        tools_menu.addSeparator()

        log_action = (
            tools_menu
            .addAction(
                self.tr("Open Log Folder")
            )
        )

        log_action.triggered.connect(
            self.open_log_folder
        )

        settings_action = (
            tools_menu
            .addAction(
                self.tr("Settings…")
            )
        )

        settings_action.triggered.connect(
            self.open_settings
        )

        #
        # View menu - what the window shows.  VideoReDo has one; its entries
        # here are the ones Snipwright has a counterpart for (rotation, zoom,
        # display properties and the plot mask have none).  Each toggle is
        # saved as it changes, as a Settings change would be.
        #
        view_menu = self.menuBar().addMenu(self.tr("View"))

        s = self.config.get("settings", {})
        charms_action = view_menu.addAction(self.tr("Show Charms Bar"))
        charms_action.setCheckable(True)
        charms_action.setChecked(bool(s.get("show_charms", False)))
        charms_action.toggled.connect(self.set_charms_visible)

        thumbs_action = view_menu.addAction(self.tr("Show Thumbnails"))
        thumbs_action.setCheckable(True)
        thumbs_action.setChecked(bool(s.get("show_thumbnails", True)))
        thumbs_action.toggled.connect(self.set_thumbnails_visible)

        # Part of the thumbnail strip, so it also goes when that is hidden.
        wave_action = view_menu.addAction(self.tr("Show Sound Waveform"))
        wave_action.setCheckable(True)
        wave_action.setChecked(bool(s.get("show_waveform", True)))
        wave_action.toggled.connect(self.set_waveform_visible)

        # The waveform's colour and scale - VideoReDo's graph colour and
        # "dB scaling" options.
        from ui.waveform_strip import (COLOUR_CHOICES, valid_colour,
                                       valid_scale)
        colour_menu = view_menu.addMenu(self.tr("Waveform Colour"))
        colour_group = QActionGroup(colour_menu)
        colour_names = {
            "grey": self.tr("Light Grey"),
            "blue": self.tr("Blue"),
            "green": self.tr("Green"),
            "yellow": self.tr("Yellow"),
            "white": self.tr("White"),
        }
        current_colour = valid_colour(s.get("waveform_colour"))
        preset = False
        for key, value in COLOUR_CHOICES:
            act = colour_menu.addAction(colour_names[key])
            act.setCheckable(True)
            act.setChecked(value == current_colour)
            preset = preset or value == current_colour
            act.setActionGroup(colour_group)
            act.triggered.connect(
                lambda _checked=False, v=value: self.set_waveform_colour(v))
        colour_menu.addSeparator()
        custom = colour_menu.addAction(self.tr("Custom…"))
        custom.setCheckable(True)
        custom.setChecked(not preset)
        custom.setActionGroup(colour_group)
        custom.triggered.connect(
            lambda _checked=False: self.choose_waveform_colour())
        self._colour_group = colour_group
        self._custom_colour_action = custom

        scale_menu = view_menu.addMenu(self.tr("Waveform Scale"))
        scale_group = QActionGroup(scale_menu)
        current_scale = valid_scale(s.get("waveform_scale"))
        for label, value in ((self.tr("Decibels"), "db"),
                             (self.tr("Linear"), "linear")):
            act = scale_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(value == current_scale)
            act.setActionGroup(scale_group)
            act.triggered.connect(
                lambda _checked=False, v=value: self.set_waveform_scale(v))

        # How far apart in time the thumbnails are, and the gap between
        # them - VideoReDo's thumbnail options, Zoom Out/In on F7/F8 as
        # there.
        # Built before the thumbnail bar exists, so both read the setting.
        from ui.thumbnail_bar import (INTERVAL_CHOICES, SPACING_CHOICES,
                                      _valid_spacing)
        interval_menu = view_menu.addMenu(self.tr("Thumbnail Interval"))
        interval_group = QActionGroup(interval_menu)
        self._interval_actions = {}
        for value in INTERVAL_CHOICES:
            act = interval_menu.addAction(self._interval_label(value))
            act.setCheckable(True)
            act.setActionGroup(interval_group)
            act.triggered.connect(
                lambda _checked=False, v=value: self.set_thumbnail_interval(v))
            self._interval_actions[value] = act
        interval_menu.addSeparator()
        zoom_out = interval_menu.addAction(
            self._menu_label(self.tr("Zoom Out"), "thumbnails_zoom_out"))
        zoom_out.triggered.connect(
            lambda _checked=False: self.zoom_thumbnails(+1))
        zoom_in = interval_menu.addAction(
            self._menu_label(self.tr("Zoom In"), "thumbnails_zoom_in"))
        zoom_in.triggered.connect(
            lambda _checked=False: self.zoom_thumbnails(-1))
        self._check_interval_action()

        spacing_menu = view_menu.addMenu(self.tr("Thumbnail Spacing"))
        spacing_group = QActionGroup(spacing_menu)
        current_spacing = _valid_spacing(s.get("thumbnail_spacing"))
        for value in SPACING_CHOICES:
            label = (self.tr("Touching") if value == 0
                     else self.tr("%d pixels") % value)
            act = spacing_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(value == current_spacing)
            act.setActionGroup(spacing_group)
            act.triggered.connect(
                lambda _checked=False, v=value: self.set_thumbnail_spacing(v))

        # The picture type (I/P/B) display - set here only; it was once in
        # Settings > General too.  Saved to settings.frame_type_display.
        type_menu = view_menu.addMenu(self.tr("Show Picture Type"))
        type_group = QActionGroup(type_menu)
        current_type = s.get("frame_type_display", "none")
        for label, mode in (
                (self.tr("None"), "none"),
                (self.tr("On Thumbnails"), "thumbnails"),
                (self.tr("On Preview"), "preview"),
                (self.tr("On Both"), "both")):
            act = type_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(mode == current_type)
            act.setActionGroup(type_group)
            act.triggered.connect(
                lambda _checked=False, m=mode: self.set_picture_type(m))

        view_menu.addSeparator()

        fullscreen_action = view_menu.addAction(
            self._menu_label(self.tr("Full Screen"), "full_screen"))
        fullscreen_action.setCheckable(True)
        fullscreen_action.setChecked(self.isFullScreen())
        fullscreen_action.triggered.connect(
            lambda _checked=False: self.toggle_full_screen())
        self._fullscreen_action = fullscreen_action

        #
        # Extras menu - companion-app launchers and optional add-on features
        # (the TMDB/TVDB renamer will land here later).
        #
        extras_menu = self.menuBar().addMenu(self.tr("Extras"))

        renamer_action = extras_menu.addAction(self.tr("TV Renamer…"))
        renamer_action.triggered.connect(self._open_renamer)

        film_action = extras_menu.addAction(self.tr("Film Renamer…"))
        film_action.triggered.connect(self._open_film_renamer)

        watcher_action = extras_menu.addAction(self.tr("Launch Snipwright Watcher"))
        watcher_action.triggered.connect(self._launch_watcher)

        #
        # Help menu - added last so it sits at the far right of the bar, the
        # conventional home for About.
        #
        help_menu = self.menuBar().addMenu(self.tr("Help"))

        guide_action = help_menu.addAction(self.tr("User Guide"))
        guide_action.setShortcut("F1")
        guide_action.triggered.connect(self.show_user_guide)

        help_menu.addSeparator()

        updates_action = help_menu.addAction(self.tr("Check for Updates…"))
        updates_action.triggered.connect(
            lambda: self.check_for_updates(manual=True)
        )

        about_action = help_menu.addAction(self.tr("About %s") % APP_NAME)
        about_action.triggered.connect(self.show_about)

    # ---------------------------------------------------------------- #
    # File > Open Recent
    # ---------------------------------------------------------------- #

    def _remember_recent(self, path):
        """Add a video to the recent-files list (newest first, max 5)."""
        recent = [p for p in self.config.get("recent_files", []) if p != path]
        recent.insert(0, path)
        del recent[5:]
        self.config["recent_files"] = recent
        save_config(self.config)

    def _forget_recent(self, path):
        """Drop a path from the recent-files list (e.g. it's gone now)."""
        current = self.config.get("recent_files", [])
        recent = [p for p in current if p != path]
        if recent != current:
            self.config["recent_files"] = recent
            save_config(self.config)

    def _clear_recent(self):
        """Empty the recent-files list."""
        if self.config.get("recent_files"):
            self.config["recent_files"] = []
            save_config(self.config)

    def _populate_recent_menu(self, recent_menu):
        """(Re)fill the File > Open Recent submenu from the saved list.

        Missing files are still listed - a recent list is a history - but shown
        greyed-out with a "(missing)" marker rather than hidden, so a source
        that has since been deleted or moved doesn't silently vanish.
        """
        recent_menu.clear()
        recent = self.config.get("recent_files", [])
        if not recent:
            act = recent_menu.addAction(self.tr("(no recent files)"))
            act.setEnabled(False)
            return
        for path in recent:
            exists = os.path.exists(path)
            label = os.path.basename(path)
            if not exists:
                label = self.tr("%s  (missing)") % label
            act = recent_menu.addAction(label)
            act.setToolTip(path)
            if not exists:
                act.setEnabled(False)
                continue
            if path.lower().endswith((".vprj", ".swproj")):
                act.triggered.connect(
                    lambda checked=False, p=path: self.load_project_file(p)
                )
            else:
                act.triggered.connect(
                    lambda checked=False, p=path: self._open_video_path(p)
                )
        recent_menu.addSeparator()
        clear_act = recent_menu.addAction(self.tr("Clear Recent"))
        clear_act.triggered.connect(self._clear_recent)

    # ---------------------------------------------------------------- #
    # Tools > Select Stream
    # ---------------------------------------------------------------- #

    def _stream_label(self, track):
        """One track as the Select Stream menu shows it, in VideoReDo's
        shape: "0x1A23 - MPEG (1 ch) (eng)"."""
        parts = []
        if track.get("pid") is not None:
            parts.append(f"0x{track['pid']:04X} - ")
        parts.append(track.get("codec") or "?")
        if track.get("size"):
            parts.append(f" ({track['size']})")
        if track.get("channels"):
            parts.append(" " + self.tr("(%d ch)") % track["channels"])
        if track.get("language"):
            parts.append(f" ({track['language']})")
        if track.get("ad"):
            parts.append(" - " + self.tr("audio description"))
        return "".join(parts)

    def _fill_stream_menus(self):
        """List the loaded file's tracks, ticking the ones in use."""
        audio = getattr(self, "audio", None)
        tracks = (audio.tracks if audio is not None
                  else {"video": [], "audio": []})
        for menu, kind in ((self._video_stream_menu, "video"),
                           (self._audio_stream_menu, "audio")):
            menu.clear()
            found = tracks.get(kind) or []
            if not found:
                none = menu.addAction(self.tr("None"))
                none.setEnabled(False)
                continue
            group = QActionGroup(menu)
            group.setExclusive(True)
            current = audio.audio_track() if kind == "audio" else 0
            for n, track in enumerate(found):
                act = menu.addAction(self._stream_label(track))
                act.setCheckable(True)
                act.setChecked(n == current)
                group.addAction(act)
                if kind == "audio":
                    act.triggered.connect(
                        lambda _checked=False, n=n: self._select_audio_track(n))
                else:
                    # Playback, the frame index, scrubbing and thumbnails
                    # all read the first video track; every recording and
                    # disc rip seen so far has only one.  Listed for
                    # information, as VideoReDo lists it.
                    act.setEnabled(n == 0)

    # ---------------------------------------------------------------- #
    # View > Thumbnail Interval
    # ---------------------------------------------------------------- #

    def _interval_label(self, seconds):
        """A menu label for a thumbnail interval, in the interface language."""
        if not seconds:
            return self.tr("Every Frame")
        number = ("%g" % seconds)
        if self.config.get("settings", {}).get("language", "en") == "de":
            number = number.replace(".", ",")
        if seconds == 1:
            return self.tr("1 second")
        return self.tr("%s seconds") % number

    def _check_interval_action(self):
        from ui.thumbnail_bar import _valid_interval
        current = _valid_interval(
            self.config.get("settings", {}).get("thumbnail_interval"))
        for value, act in getattr(self, "_interval_actions", {}).items():
            act.setChecked(value == current)
