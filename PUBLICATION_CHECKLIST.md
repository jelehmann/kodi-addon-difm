# Kodi publication checklist — DI.FM 1.0.4.2

The add-on lives at the repository root. This checklist is a development file: it is marked `export-ignore` in `.gitattributes` and is left out of the package built with `git archive`.

## Implemented in the 1.0.4.2 candidate

- [x] Native Kodi player; English/French/German localization; account-based Premium streams
- [x] Cached sessions, renewal after HTTP 401/403, atomic session storage
- [x] Portable Windows/Unix playback-state locking and atomic writes
- [x] Legacy directory-lock compatibility retained for DI.FM updates
- [x] Playback instance checks to avoid stale track metadata
- [x] Authenticated redirects disabled and playlist URL validation strengthened
- [x] Controlled retry of transient track detail failures
- [x] Favorite channel IDs normalized as strings
- [x] Non-blocking playback startup, metadata fetched at start and at track end, stream fallback
- [x] No bundled Python bytecode or source-repository development files in the exported Kodi package
- [x] `addon.xml` set to 1.0.4.2
- [x] Quality options labelled by codec; stored values unchanged
- [x] Clear wrong-password message; malformed API data handled
- [x] Catalogue cache (5 min), confirmed stream host reused without probing
- [x] All six AudioAddict networks selectable at the top level, sessions per network
- [x] Cover images limited by file signature, format and pixel count before decoding
- [x] Fullscreen background uses the track cover with adaptive gradient sides
- [x] Sign-in uses API client credentials accepted by `member_sessions`
- [x] Stream that ends by itself is reconnected on the same channel; gives up with a dialog after 10 failed attempts
- [x] Other channels of the add-on removed from Kodi's music queue once a channel plays
- [x] Setting to switch to the fullscreen view when a channel starts (off by default)
- [x] Sleep timer: menu entry above Settings, dialog with countdown, 5-minute stepper and clear button; the service stops the add-on's playback and shows the countdown in the fullscreen view

## Before submitting 1.0.4.2 to Kodi

- [x] Before testing, switch on debug logging in Kodi: Settings → System → Logging → "Enable debug logging" (the Settings level must be "Advanced" or "Expert" for the Logging section to show). The add-on logs at debug level only, so without it `kodi.log` contains none of its `[plugin.audio.difm]` lines. Switch it off again afterwards.

- [x] Restart Kodi before the test run so that `kodi.log` starts empty (the previous run is kept as `kodi.old.log`); on Windows the file is in `%APPDATA%\Kodi\`

- [x] Quality setting: the three codec labels show, a previously chosen quality is still selected, and each option plays

- [x] Settings entry: dialog opens and Kodi stays in the menu

- [ ] First start without account: after entering it the networks appear

- [x] Title/cover appear within a few seconds of a channel start, and change at track end

- [x] Second channel start on the same network is quicker; a failed start is followed by a normal one

- [x] On every network: browse, play, track cover in fullscreen, add/remove a favourite

- [ ] **Important**: Clarify permission to name the other networks (confirmed for DI.FM only)

- [ ] Decide on add-on id and name now that it covers more than DI.FM

- [x] Verify the cover/gradient background and track-change transition in fullscreen on the target skins

- [ ] Confirm `script.module.pil` resolves on every supported platform

- [x] Confirm clean upgrade from the currently installed DI.FM release

- [x] Play multiple stations and verify metadata/artwork updates

- [x] Test add/remove favorites and context-menu status

- [x] Test stop/restart and switching quickly between streams

- [x] Sleep timer dialog: "Sleep Timer" shows above "Settings"; the dialog looks right on the target skins (texts fit, focus visible), `+`/`-` change the time in 5-minute steps and the countdown starts at once and runs as HH:MM:SS; "Clear Sleep Timer" shows "Off"; Back and "Close" close it and a running timer is shown again on reopening

- [x] Sleep timer in fullscreen: while a timer runs, HH:MM shows at the top left one line below the skin's header, counts down by the minute, is still there after leaving and re-entering fullscreen, and disappears when the timer ends or is cleared; Kodi stays stable when fullscreen is opened and closed repeatedly

- [x] Sleep timer switch: "Show countdown in fullscreen" in the dialog shows On/Off, is remembered after closing the dialog and after a Kodi restart, and switched off the countdown disappears from the fullscreen view within a second while the timer keeps running

- [x] Sleep timer end: playback stops when the countdown reaches zero and is not reconnected; nothing else that plays (video, local music) is stopped

- [x] Fullscreen setting: off by default and Kodi stays in the list on a channel start; switched on, the fullscreen view opens within a few seconds of each start, and the change applies without restarting Kodi

- [ ] German: with Kodi set to German, menus, settings, dialogs and the add-on description show in German

- [ ] Reconnect: while a channel plays, cut the network connection for about a minute and restore it. Playback of the same channel resumes by itself, with "Reconnecting (n/10)" notices in between, and title/cover come back

- [ ] Reconnect gives up: cut the connection and leave it off. After 10 attempts (about four minutes) a dialog says that playback was stopped, and no further attempt follows

- [ ] Reconnect respects the user: stopping a channel does not restart it; starting another channel during the attempts ends them

- [ ] After a channel start the log shows `Removed n queued channel(s)`, and no `playing stream mismatch` line repeats every 15 s

- [x] Check `kodi.log` for unexpected errors: no `error` lines naming `plugin.audio.difm`, no Python traceback, and read the `[plugin.audio.difm]` debug lines for mismatches, fallbacks and rejected stream probes

- [x] Run the official Kodi addon-checker on the exported `plugin.audio.difm` folder

- [x] Confirm Kodi package contains `LICENSE.txt` but no `PUBLICATION_CHECKLIST.md`

- [ ] Submit a new PR from an up-to-date `upstream/omega` branch

## Deferred

- [ ] Validate JSON authentication payload types (`null`, `[]`, `{}`) and raise `AudioAddictError` when invalid
- [ ] End-to-end stream redirect / `getPlayingFile()` tests
- [ ] Temporary network outage/recovery tests
- [ ] Dynamic changes of credentials while service is active (not necessary for V1)
- [ ] Optional V2 features: interactive controls, track-level progress
