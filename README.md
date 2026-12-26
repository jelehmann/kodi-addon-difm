# DI.FM for Kodi — v1.0.4.2

Unofficial community DI.FM / AudioAddict music add-on for Kodi. Besides DI.FM
it covers the other AudioAddict networks: RadioTunes, ROCKRADIO, JAZZRADIO,
ClassicalRadio and ZenRadio.

## V1 scope

The V1 deliberately provides a simple linear-radio experience using Kodi's
native player:

- AudioAddict account login with cached/reused sessions
- network selection at the top level, then per network the current channel
  list and style filters
- Popular and New views
- favourites synchronised with the AudioAddict account, kept per network
- Premium stream quality selection
- multiple stream-server fallback
- dynamic title, artist and track-cover updates
- channel artwork exposed as Kodi fanart; during playback the fullscreen
  background shows the current track cover, centred between colour
  gradients derived from the cover
- sleep timer: stops playback after a time chosen in 5-minute steps
- English, French and German localisation
- no custom player UI

The channel directory of a network is fetched from AudioAddict when one of its
Kodi views is opened and reused for five minutes; it needs no sign-in.

## Architecture

`default.py`, `service.py`
: Thin Kodi entry points that only import and start the modules below.

`resources/lib/plugin.py`
: Kodi plugin logic. Builds directories and resolves a selected station
  to a linear Premium stream.

`resources/lib/metadata_service.py`
: Lightweight background service. When a stream of this add-on starts, and
  then at the end of each track, it fetches Now Playing metadata and updates
  Kodi's actual playing `ListItem`, allowing title/artist/cover changes to
  propagate to Estuary, the Kodi web interface and remote controls such as
  Kore.

`resources/lib/client.py`
: AudioAddict client, one instance per network (`NETWORKS` table). Handles authentication/session renewal, channel
  metadata, favourites and Premium PLS stream resolution.

`resources/lib/artwork.py`
: Builds the fullscreen background: downloads the square track cover and
  composes a screen-sized image with the untouched cover in the centre and,
  on both sides, an abstract gradient derived from the cover's edge colours
  (five vertical zones per side, analysed in OKLab; Pillow). Results are
  cached in the add-on profile. Tunable values live in `CONFIG`.

`resources/lib/helpers.py`
: Image URL normalisation and Kodi `ListItem` helpers.

`resources/lib/state.py`
: Atomic playback-state storage inside the add-on profile, with portable Windows/Unix
  file locks and compatibility handling for legacy directory-based locks.

## Authentication and session handling

The user's AudioAddict email/password remain Kodi settings. A successful
AudioAddict session is cached in the add-on profile and reused across restarts.
If the server rejects that session with HTTP 401/403, the add-on deletes the
cached session and performs one fresh login automatically.

## Premium quality mapping

- AAC-HE 64 kb/s → stored as `Medium` → `premium_medium`
- AAC 128 kb/s → stored as `High` → `premium`
- MP3 320 kb/s → stored as `Ultra` → `premium_high`

Changing this setting affects the next time a stream is opened. V1 does not
interrupt/restart an already playing stream when the quality setting changes.

## Reliability and security in 1.0.2

- Portable cross-process playback-state locking on Windows and Unix-like systems.
- Playback instance identifiers prevent stale track metadata from previous playbacks.
- Authentication requests do not automatically follow redirects that could disclose credentials.
- Playlist and stream destinations receive additional URL validation.
- Temporary track detail failures are retried with controlled timing.
- Favourite channel identifiers are normalized consistently.

## V2 candidates

- per-track progress using a track-by-track playback engine
- apply a quality change without manually stopping/restarting playback
- optional interactive DI.FM functions (Like / Dislike / Next) only if there
  is enough user value to justify the additional Kodi UI complexity
- improved behaviour/recovery after a temporary network loss

## Publication status

This add-on is published as an unofficial Kodi community add-on.

- Kodi Omega compatibility: validated with `kodi-addon-checker`
- GitHub repository: https://github.com/edouardduliege/kodi-addon-difm
- Maintainer: Édouard Duliège
- Initial Kodi repository submission: PR #4826 (Omega branch)
- DI.FM has confirmed that the DI.FM name may be used in text for this unofficial add-on, but requested that the official DI.FM logo not be used

This is an unofficial community add-on. It is not affiliated with, endorsed by, or supported by DI.FM or AudioAddict.

The add-on relies on AudioAddict endpoints that are not supported as a public API and may therefore change without notice.

## Changelog

### 1.0.4.2

- New switch "Show countdown in fullscreen" in the sleep timer dialog: turns
  the countdown in the fullscreen music view off or on (on by default). It
  applies at once and is remembered.

### 1.0.4.1

- Sleep timer: the new entry "Sleep Timer" above "Settings" opens a dialog
  with a stepper in 5-minute steps (up to 12 hours). Each step starts the
  timer at once with the duration shown, the running countdown is displayed
  as HH:MM:SS, and "Clear Sleep Timer" switches it off. When the time is
  up, the add-on's playback stops. The timer does not survive a Kodi
  restart. The dialog can also be opened from anywhere, for example from
  a key mapped in a keymap, with
  `RunPlugin(plugin://plugin.audio.difm/?action=sleep_timer)`.
- While a sleep timer runs, the fullscreen music view shows the remaining
  time as HH:MM at the top left, one line below the skin's header. It uses
  a monospaced font if the skin has one, otherwise a small standard font.
- Fixed: "Switch to the fullscreen view when a channel starts" had no
  effect. The switch was requested while Kodi's busy dialog of the start
  was still open, and Kodi refuses to change windows then. It now waits for
  the dialog to close and retries until the fullscreen view shows (for up
  to 15 seconds).

### 1.0.4.0

- New setting "Switch to the fullscreen view when a channel starts"
  (off by default). When on, Kodi shows the fullscreen music view as soon
  as a channel plays, however it was started.
- German translation of the add-on and of its description.

### 1.0.3.3

- A stream that ends by itself (connection lost, server maintenance) is
  started again on the same channel instead of Kodi moving on to the next
  channel of the list. After 10 failed attempts in a row (about four
  minutes) the add-on stops trying and says so in a dialog.
- For that, the other channels of the add-on are taken out of Kodi's music
  queue once a channel plays, so "next"/"previous" in the player no longer
  jump to the neighbouring channels.
- Title and cover no longer stay empty when Kodi starts a queued channel by
  itself.

### 1.0.3.2

- The quality setting shows the codec (AAC-HE 64 kb/s, AAC 128 kb/s,
  MP3 320 kb/s) instead of Medium / High / Ultra. The stored values are
  unchanged, so existing installs keep their selection.
- Network display names used in titles and track texts: DI.FM, RadioTunes,
  RockRadio, JazzRadio, ClassicalRadio, ZenRadio.

### 1.0.3.1

Fixes

- A wrong email or password is reported as such instead of "sign-in failed
  (HTTP 422)".
- Unexpected API data (wrong JSON shapes) no longer ends in the generic error
  dialog; malformed entries are skipped and invalid answers are reported.
- A malformed favourite id gets its specific message.
- "Settings" is an action instead of a folder, so closing the dialog no
  longer leaves an empty directory. After entering the account on first
  start, the networks are shown right away.
- A square channel image is no longer stretched in fullscreen: when a track
  has no cover it is composed the same way as a cover, and it is not used
  as the initial background.

Optimisations

- The service reacts to the start of a playback and fetches the first track
  data at once instead of up to 15 seconds later.
- While playing, the next request is scheduled for the end of the current
  track (between 10 and 120 seconds) instead of every 15 seconds.
- Channel catalogues are fetched without a session and cached for five
  minutes.
- A stream host that was seen playing is reused for the next start on that
  network without probing; if that start is not confirmed, the following
  one probes again.
- Title, artist and small cover are shown before the fullscreen background
  has been composed.

### 1.0.3.0

Multi-network support.

- The top level lists the AudioAddict networks (DI.FM, RadioTunes, ROCKRADIO,
  JAZZRADIO, ClassicalRadio, ZenRadio); each has the familiar menu below it.
  "New" is only offered where the network has that section.
- One account for all networks. The listen key is shared, so playing needs
  a single sign-in; a session is created per network only when its channel
  lists or favourites are opened, because session keys are network-bound.
- Now Playing metadata is fetched without a session.
- A listen key rejected by a stream host triggers one fresh sign-in.
- Bookmarks from earlier releases keep working and mean DI.FM.
- The add-on id and name are unchanged for now.

### 1.0.2.5

- Further hardening of the cover background: the file signature is checked
  before the image library opens a cover, so only the JPEG, PNG or WebP
  decoder ever sees the data.

### 1.0.2.4

- Hardening of the cover background: only JPEG, PNG and WebP covers are
  accepted, and images above 20 megapixels are rejected from the header
  before any pixel data is decoded.

### 1.0.2.3

- The fullscreen music background now shows the current track cover instead
  of the channel artwork. Because skins scale fanart to fill the screen, the
  add-on composes a screen-sized image: the square cover centred and
  unmodified, with the side areas filled by a soft multi-stop gradient
  generated from the cover (representative colours of five vertical zones at
  each edge, slightly darkened and desaturated, dithered against banding).
  Channel artwork is used only when a track has no cover.
- New dependency: `script.module.pil` (Pillow).
- Transitions between covers are drawn by the skin; the add-on cannot set
  their duration.

### 1.0.2.1

Sign-in fix and alignment with the Kodi add-on rules.

- Fixes sign-in failing with "HTTP Basic: Access denied" (HTTP 401): the
  AudioAddict API rejected the client credentials sent with the login request.
- String IDs moved to the 30000 range reserved for plugins.
- Logging at debug level only.
- Entry points reduced to thin stubs; logic lives in `resources/lib`.
- Add-on moved to the repository root, LF line endings enforced.

### 1.0.2

Maintenance release harmonizing the AudioAddict add-on family.

- Portable Windows/Unix state locking and atomic updates.
- Hardened authenticated requests and playlist URL handling.
- Improved playback-state isolation and metadata retry behaviour.
- Normalized favorite IDs and improved diagnostics.
- Preserved compatibility handling for legacy DI.FM lock directories.

### 1.0.1

Maintenance and robustness update.

- Improves stream-server fallback when HEAD requests are inconclusive.
- Replaces the custom stale-lock mechanism with Linux `flock()`.
- Writes the AudioAddict session cache atomically with restrictive permissions.
- Requires configured credentials before opening the add-on root.
- Starts playback without waiting for optional initial Now Playing metadata.
- Restricts the supported platform to Linux.
- Includes `LICENSE.txt` inside the add-on package.
- Corrects PO header newline formatting.

## 1.0.0 initial public release

- First public release submitted to the official Kodi repository.
- Adds robust session invalidation when account credentials change.
- Prevents stale metadata updates from overwriting a newly started stream.
- Makes playback-state writes atomic and coordinates shared state updates.
- Makes optional session/state cache writes non-blocking for playback.
- Includes the packaged GPL-3.0 license file.

## 0.6.3 stability and maintenance update

* Reduces unnecessary AudioAddict API calls during Now Playing updates.
* Reuses the current session directly and only re-authenticates after HTTP 401/403.
* Fetches detailed track metadata only when the current track changes.
* Improves favourites error handling so API failures are no longer treated as an empty favourites list.
* Refreshes the Kodi directory after adding or removing a favourite.
* Improves user-facing error handling while keeping technical details in the Kodi log.
* Opens add-on settings and exits cleanly when account credentials are missing.
* Uses the add-on version dynamically in the HTTP User-Agent.
* Removes unused interactive/V2 localisation strings and redundant player code.
* Adds additional logging for previously silent file/state errors.

## 0.6.2 settings schema fix

Kodi's v2 add-on settings format requires empty editable string fields to use
a self-closing `<default/>` and `<constraints><allowempty>true</allowempty></constraints>`.
This restores the visible DI.FM/AudioAddict e-mail field and masked
password field while preserving the existing setting IDs.

## 0.6.1 settings fix

- Restores the DI.FM/AudioAddict account e-mail field in Kodi settings.
- The configured e-mail remains visible so the active account can be identified.
- The password remains masked.
- Existing stored values are preserved by keeping the same setting IDs (`email`, `password`).
