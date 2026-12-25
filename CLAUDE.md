# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

An unofficial Kodi (Omega, Python 3) audio add-on for DI.FM / AudioAddict Premium streams. The add-on lives at the repository root (`addon.xml`, `default.py`, `service.py`, `resources/`), as the Kodi submission guide asks. Development files that must not ship (`CLAUDE.md`, `PUBLICATION_CHECKLIST.md`, `.gitignore`, `.gitattributes`) are marked `export-ignore` in `.gitattributes`; add any new development file there too. Build the package with `git archive`, never by zipping the working tree.

## Commands

There is no build step, test suite, linter config or dependency manifest. The code imports `xbmc`, `xbmcaddon`, `xbmcgui`, `xbmcplugin` and `xbmcvfs`, which only exist inside Kodi, so modules cannot be imported or run with a plain Python interpreter.

- Syntax check without Kodi: `python -m compileall -q default.py service.py resources` (delete the resulting `__pycache__` afterwards)
- Export the package (committed content only): `mkdir -p build/plugin.audio.difm && git archive HEAD | tar -x -C build/plugin.audio.difm`
- Publication validation: `kodi-addon-checker --branch omega build/plugin.audio.difm` (install with `pip install kodi-addon-checker`). The checker requires the folder name to equal the add-on id, so run it on the export, not on the repository root. It should report no problems and no warnings.
- Functional testing is manual inside Kodi: install the exported `plugin.audio.difm` folder into Kodi's `addons/` directory (or symlink the repository there under that name) and watch `kodi.log`. All log lines are prefixed `[plugin.audio.difm]`; everything is logged at `LOGDEBUG`, so enable debug logging in Kodi to see anything. `PUBLICATION_CHECKLIST.md` lists the manual scenarios to run before a release.

## Architecture

`default.py` and `service.py` are thin entry-point stubs (the addon checker warns about entry points longer than 15 lines); keep logic out of them. Two separate Kodi-launched processes share state through a JSON file in the add-on profile directory:

1. **`resources/lib/plugin.py` (plugin source, started by `default.py`)** is invoked once per directory listing or action, with routing by the `action` query parameter in `run()`. For `action=play` it resolves a stream URL, writes a fresh playback state (including a new `playback_instance_id` UUID) via `save_state()`, then hands the URL to Kodi's native player with `setResolvedUrl`. It does not wait for track metadata.
2. **`resources/lib/metadata_service.py` (long-running service, started by `service.py`)** wakes every 15 s. If the state says `mode == "linear"` and Kodi's `getPlayingFile()` equals the stored `stream_url`, it polls Now Playing and mutates Kodi's actual playing `ListItem` through `player.updateInfoTag()`, so title/artist/cover propagate to skins, the web interface and Kore.

Because a user can switch stations while the service is mid-poll, `update_linear_metadata()` re-reads the state and re-checks `getPlayingFile()` several times before writing, and persists results only through `update_state_if_current()`, which compares `stream_url`, `channel_key` and `playback_instance_id` under the lock. Keep these guards intact when changing the service: they are what prevents stale metadata from a previous playback overwriting a new one.

`resources/lib/state.py` owns that shared file (`playback_state.json`): writes are atomic (temp file + `os.replace`) and serialized by a kernel file lock (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows) on `playback_state.lock`. Older releases used a lock *directory* of the same name; `_state_lock()` removes it on first use, and that migration must stay for upgrades. State functions swallow and log their own errors so that playback never fails because of state I/O.

`resources/lib/client.py` (`AudioAddictClient`) is the only code that talks to the network:

- **Session**: login posts to `/member_sessions` and caches `session_key`, `user_id`, `listen_key` plus a SHA-256 fingerprint of the configured credentials in `session.json`. `_ensure_session()` discards the cache if the fingerprint no longer matches the settings; `_get()` / `_write()` clear the session and re-login exactly once on HTTP 401/403.
- **Redirect policy**: every authenticated request uses `allow_redirects=False`. The PLS playlist URL carries the listen key, so `_fetch_playlist()` follows only same-origin HTTPS redirects. Stream candidates and each probe redirect hop must pass `_is_public_stream_url()` (scheme, no userinfo, all resolved addresses globally routable).
- **Stream resolution**: `resolve_stream()` probes at most the first two playlist servers with short streamed GETs. A 2xx wins; an explicit HTTP rejection is negative; a timeout or connection error is *inconclusive* and that URL may still be handed to Kodi. If both probes are rejected and more servers exist, the next unprobed one is returned.
- **Now Playing**: `current_track()` always fetches the lightweight `/currently_playing` list and only fetches `/tracks/{id}` when the track ID differs from `known_track_id`. It marks the result with `_details_loaded`; when false, the service schedules a retry via `track_details_retry_at` (60 s).

`resources/lib/artwork.py` builds the fullscreen background. Skins scale whatever is in the `fanart` art slot to fill the screen and an add-on cannot change that, and the AudioAddict image CDN ignores its `pad` parameter and never upscales. So the service downloads the square track cover and composes a JPEG at the GUI resolution (Pillow, imported lazily): the cover pasted unmodified in the centre, and each side filled with an abstract gradient derived from that side's edge colours. `analyse_cover()` downsamples to 128x128, clusters the outer 15% strip of each side per vertical zone in OKLab (largest cluster wins, so lettering and logos are ignored) and blends slightly towards the global palette; `_side_gradient()` renders a small 32x256 gradient in pure Python and lets Pillow scale it up, so cost does not grow with screen size, then adds fine noise against banding. All tunables are in `CONFIG`, which is part of the cache key. Files live under `cover_fanart/` in the profile, named by a hash of cover URL, canvas size and config (Kodi caches textures by path), pruned to the newest few. Covers are untrusted input: besides the 8 MB download cap, `_open_cover()` checks the file signature (JPEG/PNG/WebP) before calling `Image.open()`, so no other Pillow plugin sees the data, and passes `formats=` where Pillow supports it (8.0+; the declared minimum is 5.1.0, hence the `TypeError` fallback). `compose_background()` then re-checks the format and the pixel count (20 MP) from the header before `convert()` decodes anything. Keep these checks ahead of any decode. If analysis fails a neutral dark gradient is used; if download or Pillow fails it falls back to the plain cover, then to channel artwork. Crossfades between backgrounds are the skin's business and cannot be set from the add-on. `compose_background()` can be exercised outside Kodi by stubbing the `xbmc*` modules.

The channel directory is fetched from `/channel_filters` on every listing; there is deliberately no local channel cache. "All channels" is the filter with key `default`.

## Conventions

- **Errors**: raise `AudioAddictError` with an already-localized message for anything the user should see; `plugin.py` shows it in a dialog. Any other exception is shown as a generic error (string 30031) with details only in the log.
- **Logging**: use `xbmc.LOGDEBUG` only, as the Kodi add-on rules require; no `LOGINFO`/`LOGWARNING`/`LOGERROR` and no `print()`. Never log full URLs. They can contain the listen key in the query string, so pass them through `_safe_url_for_log()` / `safe_url_for_log()` first.
- **Localization**: every user-facing string goes through `getLocalizedString()` and must be added to both `resources/language/resource.language.en_gb/strings.po` and `resource.language.fr_fr/strings.po`. IDs must stay within 30000–30999, the range Kodi reserves for plugins. Existing ranges: 30000–30006 settings, 30010–30015 root menu, 30030–30038 plugin errors, 30041–30045 favourites, 30100–30112 client errors. In the `en_gb` file `msgstr` stays empty; in other languages `msgid` keeps the English text and `msgstr` holds the translation.
- **IDs**: channel and favourite IDs are compared as strings throughout (`str(channel["id"])`); they are converted to `int` only when calling the favourite write endpoints.
- **Settings**: `email`, `password` and `quality` setting IDs must not be renamed, since existing installs store values under them. Empty editable string settings need `<default/>` plus `<allowempty>true</allowempty>` or Kodi hides the field. The quality option values (`Medium`, `High`, `Ultra`) are the keys of `AudioAddictClient.QUALITY_MAP`.
- **Branding**: DI.FM permits the name in text but asked that the official DI.FM logo not be used; do not introduce it in `icon.png`, `fanart.jpg` or elsewhere.
- **Scope**: V1 is intentionally linear radio on Kodi's native player with no custom player UI. Interactive features (like/dislike/skip, sleep timer, per-track progress) are listed as V2 candidates in `README.md` and are not part of the current code path.

## Releasing

A version bump touches several places that must agree: the `version` attribute and `<news>` block in `addon.xml`, the title and changelog in `README.md`, and `PUBLICATION_CHECKLIST.md`. Submissions go to the official Kodi repository as a PR against its `omega` branch, with a single commit whose message is `[plugin.audio.difm] <version>`.

Line endings are LF everywhere, enforced by `.gitattributes` (`* text=auto eol=lf`); the Kodi rules require UNIX end-of-line in all text files.
