"""Every hover tooltip the GUI shows, in one place.

Edit the texts here and restart the GUI (`python main_gui.py`) to see how they fit. Nothing else needs
to change: the widgets in main_gui.py look the texts up by the keys below. A "\n" starts a new line, long
lines wrap on their own (the hover box is at most about 640 pixels wide).

Not in this file: the status icons themselves (main_gui.STATUS_ICONS), and the hover text that shows the
full content of a table cell that was cut off with "..." (that is the cell's own text).
"""

# --- Mappings tab: the editor's field titles. Keys match MappingsTab.FORM_LAYOUT, plus the buttons below.
FIELD_HELP = {
    "name": "The repository on GitHub (owner/repo). It identifies this entry and cannot be changed here. "
            "For a renamed repository, add the new name and remove the old entry.",
    "github": "Open this repository's page on GitHub in your web browser.",
    "folder": "Name of this repository's folder inside the destination (mapping.json: folder). "
                  "Empty = the default, \"repo (owner)\".",
    "destination": "The folder that holds this repository's folder. Finished downloads go to "
                   "<destination>/<folder name>[/<subfolder>]. Empty = the default download folder from Settings.",
    "subfolder": "Optional folders below the folder name, separated by / or \\ (for example Nightly/x64). "
                 "Downloads go there instead of straight into the folder name.",
    "release_folders": "The release types whose folders count towards the Limit, comma separated "
                       "(for example Release, Pre-release; mapping.json: limit_release_type_folders). "
                       "Empty = detect Release and Pre-release automatically. "
                       "It does not change what is downloaded; use Skiplist for that.",
    "limit": "Warn (Folder limits tab) when more than this many release folders exist for this repository. "
             "0 = no warning. The warning never deletes anything.",
    "recheck": "Minutes to wait between re-checks of a new release, comma separated (for example 3, 10, 30, 120). "
               "Empty = use the default shown next to it.",
    "default_recheck": "The re-check schedule used when Recheck is empty (set in Settings).",
    "skiplist": "Release types to ignore for this repository, comma separated: Release, Pre-release. "
                "A matching notification is logged as a warning and nothing is downloaded. Empty = download both.",
    "sanity_check": "Warns (Warnings tab) when a finished release has a different number of files than the previous "
                    "one.\n"
                    "Compare with previous release: the previous successful release of this repository, whatever its "
                    "tag (the default).\n"
                    "Compare same tag only: only a release with the same tag. Only useful for a repository that "
                    "re-uses tags (a rolling \"nightly\" next to versioned releases, or one re-published tag per "
                    "platform). If every release has a new tag, it never finds anything to compare with and so "
                    "never warns.\n"
                    "Off: never warn.\n"
                    "Each repository is compared only with its own earlier releases, so several repositories using "
                    "the same tag do not affect each other.",
    "last_seen": "When the last GitHub notification for this repository arrived (set by the daemon).",
    "last_finalized": "When a release was last moved to its destination (set by the daemon).",
    "last_filecount": "Number of files in the release that was last moved to its destination, stored in "
                      "mapping.json as last_finalized_file_count (set by the daemon together with Last finalized). "
                      "The Files column of the table shows the newest release, finished or not. "
                      "- = not known yet.",
    "shared_destination": "Tick this when this repository shares its destination folder with other repositories on "
                          "purpose (for example one repository per platform that all go to the same folder). "
                          "The shared-folder notice in the Doctor and --mapping-validate is then not shown for it "
                          "(it is hidden once every repository of the group is ticked). mapping.json: shared_destination.",
    "active": "Switched on: new releases of this repository are downloaded.\n"
              "Switched off: new notifications are ignored and their emails stay unread in the mailbox; jobs "
              "already queued still finish (mapping.json: active).",
    "finish_now": "Skip the waiting re-checks of a pending job of this repository (you pick which one) and finish it: "
                  "the daemon makes one more check at once, downloads what is still missing and finalizes the "
                  "release. Use it when you know the release is complete.\n"
                  "Greyed out while this repository has no waiting job.",
    "fetch_again": "Open the Fetch window with the link of this repository's failed release filled in, so you can "
                   "queue it again (one final check, then finalize). Files that are missing get downloaded; the "
                   "folder the failed job finalized stays where it is, a new one is made next to it and you remove "
                   "the old one yourself if you want to.\n"
                   "Greyed out unless the Status reads Failed.",
    "open_folder": "Open this repository's folder in the file manager: destination + folder name + subfolder. "
                   "If that folder does not exist yet, the closest existing parent opens. "
                   "Double-clicking a row in the table does the same.",
}

# --- Mappings tab: the table's column headings. Keys match MappingsTab.TABLE_COLUMNS ("icon" is the legend below).
COLUMN_HELP = {
    "folder": "The repository's folder name (from mapping.json). Empty = the default, \"repo (owner)\".",
    "repo": "The GitHub repository (owner/repo).",
    "destination": "The folder that holds this repository's folder (the destination in mapping.json).",
    "tag": "Tag of the newest release for this repository.\n(R) = Release, (P) = Pre-release.",
    "last_check": "When this repository's newest release was last worked on (a check or a download).",
    "step": "Re-check step of a new release, e.g. 2 / 5: the release is checked again at the intervals from "
            "Settings (or this repository's own) in case files are added later.\n"
            "\"(+2)\" = two more jobs of this repository are waiting (for example older builds that are still being "
            "re-checked); hover the cell to list them. The step and the next check shown are the first one's.\n"
            "- = nothing is waiting.",
    "next_check": "When the next re-check is due.\n- = nothing is waiting.",
    "files": "Files held for the newest release: downloaded plus already present.\n"
             "\"8 / 16\" while some are still missing.",
    "limit": "Release folders counted / the folder limit, e.g. 12 / 15.\n"
             "A warning sign and amber text mean it is over the limit or a warning is on record.\n"
             "Just the limit until the daemon has counted (press Check folders). Empty or 0 = no limit.",
}

# The Limit cell's own hover text once the daemon has counted. {count}, {allowed} and {when} are filled in.
LIMIT_NOTE = "{count} of {allowed} allowed folders (counted {when})"

# --- Mappings tab: the status icon in the first column (hover a cell) and its "?" heading (the legend).
# Keys match main_gui.STATUS_ICONS.
STATUS_HINTS = {
    "Running": "A job is being processed now.",
    "Queued": "A check is due and waiting its turn.",
    "Waiting": "The next recheck is scheduled for later.",
    "Idle": "Nothing pending.",
    "Inactive": "This repository is switched off (active is unchecked); new notifications are ignored.",
    "Failed": "The last job failed.",
}
STATUS_LEGEND_TITLE = "Status"

# --- Buttons and small controls.
CONTROL_HELP = {
    "dark_mode": "Switch between the light and the dark colors. The choice is remembered (gui.dark_mode in config.json).",
    "backup": "Back up state.db, config.json and mapping.json (and .env if you tick it) into a zip file, now or on a "
              "schedule the daemon keeps. Opens its own window.",
    "viewer": "Send a read-only picture of what the daemon is doing (status, Mappings, warnings, completed...) to the "
              "standalone web viewer (viewer/ghaadd_viewer.py), for example on a server. The daemon connects out; no "
              "paths are sent. Opens its own window.",
    "queue_counts": "Jobs waiting in the queue.\n"
                    "Due now: their check time has come, so the next poll (or Poll now) processes them. This is the "
                    "number the daemon prints as \"Processing N due queue job(s)\".\n"
                    "Due later: re-checks of recent releases whose time has not come yet.",
    "choose_warnings": "Choose which kinds of warning may pop up a notification. The Warnings tab and its unread "
                       "counter still show every warning. By default API (a release that was replaced or removed) "
                       "and LIMIT (which has its own notification) are silent. The checklist has its own Save and Cancel: "
                       "Save applies at once, whatever you do with this window's Save.",
    "poll_now": "Poll the mailbox now and process everything that is due, then restart the countdown.\n"
                "Also works while paused (one poll, then it stays paused) and while polling is switched off.",
    "poll_one": "Poll one item: take at most one new notification and process at most one queue item "
                "(the same as --single, but in the running daemon), then restart the countdown.\n"
                "Handy to try something out without working through everything that is waiting.",
    "fetch_release": "Queue one release by its GitHub link (github.com/owner/repo/releases/tag/<tag>), for example one "
                     "you found while browsing or an old release that was never picked up. A repository that is "
                     "not mapped yet is added without a destination. The Skiplist and the Active switch are "
                     "ignored. Then the daemon is asked for a full poll (like Poll now), so waiting emails and "
                     "other due jobs are processed too.",
    "polling_enabled": "Poll the mailbox on a schedule (config.json: polling.enabled).\n"
                       "Off: the daemon (started from the GUI, the \"GHAADD daemon\" shortcut or at login) still runs, "
                       "but stays idle and polls only when you press Poll now.\n"
                       "On the command line, \"python main.py --poll\" always polls, and a plain \"python main.py\" "
                       "does a single run and exits when this is off. Applies the next time the daemon starts.",
    "tray": "Show a GHAADD icon in the system tray (the notification area). Its menu shows or hides the window and "
            "controls the daemon, and its colour shows the daemon's state. Needs the optional packages "
            "(pip install -r requirements-optional.txt). Applies after restarting the GUI (Settings -> Save & Restart).",
    "notifications": "Pop up a notification for new warnings, failed jobs, a stopped daemon, new folder-limit warnings and "
                     "new unmapped repositories. Only while the window is hidden or minimized. Applies the next time the GUI starts.",
    "minimize_to_tray": "Minimizing hides the window in the tray instead of leaving it on the taskbar. "
                        "Off by default on Linux, where many desktops show no tray icon. Applies the next time the GUI starts.",
    "close_to_tray": "The window's close button hides it in the tray instead of ending the GUI. "
                     "Use the tray menu's Quit to close it for real. Applies the next time the GUI starts.",
    "start_minimized": "Open GHAADD minimized instead of showing the window, the way the minimize button leaves it: "
                       "hidden in the tray when \"Show the tray icon\" and \"Minimize to the tray\" are on, "
                       "otherwise on the taskbar. Applies the next time the GUI starts.",
    "start_daemon": "When the GUI starts and no daemon is running, start it (the same as the Start button).\n"
                    "A daemon that is already running is left alone, and the GUI never stops it on close.\n"
                    "Applies the next time the GUI starts.",
    "open_config": "Open config.json in your default editor, for the settings this window has no fields for\n"
                   "(the gui section: refresh time, tray, notifications ...). Missing optional settings are added first,\n"
                   "with their default values. Unsaved changes in this window are lost.",
    "create_shortcuts": "Make GHAADD shortcuts in a folder you choose.\n"
                        "Windows: \"GHAADD\" (opens the window) and \"GHAADD daemon\" (starts the daemon in the background);\n"
                        "the first one makes Windows name the notifications GHAADD. The Start menu folder is suggested.\n"
                        "The two \"Start ...\" boxes below count as they are ticked now (saved or not): the GUI shortcut then "
                        "starts with --minimized and/or --start-daemon, whatever the saved settings say later.\n"
                        "Linux: an application-menu launcher (\"ghaadd.desktop\"). It happens at once, not on Save.",
    "autostart": "Start the polling daemon by itself when you log in, with no window.\n"
                 "Windows: a scheduled task that also restarts it after a failure (or the Run key if the task cannot be made).\n"
                 "Linux: a systemd user unit; it starts when you log in, or already at boot if you run "
                 "\"loginctl enable-linger $USER\" once. macOS: a launchd agent.\n"
                 "A normal Stop is respected; nothing is started until the next login.",
    "restart": "Settings changed since the daemon started.\n"
               "Click to restart it: the job in progress finishes, the daemon stops,\n"
               "then starts again with the new settings.",
    "save_restart_gui": "Save the settings, then restart the GUI window so the settings that are read when it starts "
                        "(the tray choices and the terminal log tab lines) apply at once. Available while one of them "
                        "differs from what this window is running with.\n"
                        "The daemon is not touched and keeps running.",
    "restart_version": "The daemon runs {daemon}, this app is {app}.\n"
                       "Click to restart it: the job in progress finishes, the daemon stops,\n"
                       "then starts again with the new version.",
    "check_folders": "Ask the daemon to check now that every mapped destination exists and to count the folders of "
                     "each repository with a limit (the \"12 / 15\" in the table). Warnings of repositories that are "
                     "back under their limit, whose folder cannot be found or that left mapping.json are removed; "
                     "the others stay until the folders are fixed. It does not poll the mailbox and needs a running daemon.",
    "folder_complete": "Open the Complete folder: finished downloads of repositories without a destination wait here. "
                       "The number is how many items it holds.",
    "move_complete": "Finished downloads of repositories that now have a destination are still waiting in Complete. "
                     "Click to move them there. It does not run while the "
                     "daemon is busy with a job. Each moved release is listed in the Completed tab as \"Moved\".",
    "terminal_log": (
        "Write what the daemon prints to a .log file in the Logs folder and show it in the Terminal log tab. "
        "A running daemon applies it within about a second. Each switch-on starts a new file; switch-off closes it. "
        "Needs a running daemon; the startup default is in Settings."
    ),
    "terminal_log_startup": (
        "Start the daemon with the terminal log already on (config.json: terminal_log.enabled). "
        "A running daemon is not affected: use the Terminal log checkbox in the main view to switch it live. "
        "Applies the next time the daemon starts."
    ),
    "log_max_mb": (
        "Largest size of one .log file in megabytes (config.json: terminal_log.max_file_mb). "
        "When a file reaches it, a new, newer-named file is started. 0 = never start a new file for size."
    ),
    "log_keep": (
        "How many .log files to keep in the Logs folder (config.json: terminal_log.keep_files). "
        "The oldest are deleted beyond that. 0 = keep them all."
    ),
    "terminal_log_lines": (
        "How many of the newest log lines the Terminal log tab holds (config.json: gui.terminal_log_lines, 200 to "
        "100000). Older lines are dropped from the tab, not from the file. Applies the next time the GUI starts."
    ),
    "folder_logs": "Open the Logs folder with the terminal log files. The number is how many files it holds.",
    "folder_partial": "Open the Partial folder: downloads that did not finish completely. "
                      "The number is how many items it holds.",
    "folder_processing": "Open the Processing folder: downloads in progress. The number is how many items it holds.",
    "doctor": "Check that the installation is ready: the Gmail login (.env), config.json, mapping.json, "
              "path styles and that every mapped destination exists (the same checks as --doctor).",
    "stats": "Statistics: how many repositories are mapped and active, how many jobs ran per day, week, month, year and "
             "in total, the busiest and the biggest repositories and how old the history is (the same as --stats).",
    "open_repo_folder": "Open the selected repository's folder in the file manager (the same as \"Open folder\" in the "
                        "Mappings tab: destination + name + subfolder, or the nearest part of it that exists).",
    "credentials": "Your Gmail login (an app password, not your normal password) and the optional GitHub token, "
                   "stored in the .env file, and the Gmail folder the GitHub mails are read from (mailbox.folder in config.json). "
                   "The window has its own Save and Cancel and can test the login before saving. "
                   "A running daemon reads them when it starts: use Restart afterwards.",
    "internet_links": "Open the page where you create or check what this window asks for: the Gmail app password, "
                      "2-step verification, IMAP access and filters, and GitHub's token pages.",
    "show_secrets": "Show the app password and the token as plain text instead of bullets.",
    "test_gmail": "Log in to Gmail with the address and password above (nothing is saved or changed in the mailbox), "
                  "list its folders for the drop-down and check that the chosen folder exists.",
    "test_token": "Ask GitHub whether this token is accepted and how many requests per hour it allows. "
                  "Without a token GitHub allows only 60 an hour, which is too few for many repositories.",
    "doctor_attention": "This looks like a first run, or something needed is missing. Click to see what to set up.",
    "clear_filter": "Clear the filter (Esc)",
    "filter_field": "Show only rows that contain every word you type, in any order (not case sensitive). "
                    "Put \"quotes\" around words that belong together, for example \"queue: due\".",
    "open_log": "Open the log file this tab is following in your default program for .log files "
                "(usually a text editor).",
    "clear_tab": "Empty this tab: from now on it lists only what happens after this click. Nothing is deleted: "
                 "the events stay in the database (python main.py --lifecycle-log shows them), "
                 "and \"Show cleared\" brings them back. "
                 "The web viewer follows.",
    "database": "See what state.db holds and forget a period of history (a cut-off date, a period in the middle, "
                "or everything). Pending jobs are always kept; the daemon must be stopped to purge.",
    "database_purge": "Forget the ticked data of the period: back up (when ticked), delete, empty the mapping.json "
                      "dates of the period, then compact state.db. Asks first, naming every count.",
    "show_cleared": "Show again the rows \"Clear view\" hid in this tab (they were never deleted).",
}
