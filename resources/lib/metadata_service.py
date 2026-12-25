# -*- coding: utf-8 -*-
"""Background service that refreshes linear-stream Now Playing metadata.

The service reacts to the start of a playback and fetches the first track
data at once. After that it does not poll at a fixed rate: the API reports
when a track started and how long it is, so the next request is scheduled
for shortly after the track ends.
"""
from __future__ import annotations

import time
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

import xbmc
import xbmcgui

from resources.lib.artwork import cover_fanart
from resources.lib.client import (
    DEFAULT_NETWORK,
    NETWORKS,
    AudioAddictClient,
    AudioAddictError,
    network_name,
)
from resources.lib.helpers import image_url
from resources.lib.state import (
    confirm_stream_host,
    load_state,
    update_state_if_current,
)

# Seconds. POLL_DEFAULT applies when nothing is known about the track's end
# (and while idle); a scheduled wait is kept between POLL_MIN and POLL_MAX so
# that wrong timing data or a wrong device clock cannot stall updates.
POLL_DEFAULT = 15
POLL_MIN = 10
POLL_MAX = 120
TRACK_END_MARGIN = 3
DETAILS_RETRY = 60
# After a playback start the stream may need a moment before Kodi reports
# it; retry quickly for a short while instead of waiting a full interval.
FAST_RETRY = 2
FAST_WINDOW = 12
# A start counts as confirmed once the stream has played this long.
CONFIRM_AFTER = 2
CONFIRM_RECHECK = 5


def _log(message):
    xbmc.log(f"[plugin.audio.difm] {message}", xbmc.LOGDEBUG)


def safe_url_for_log(url):
    """Return a URL representation without query parameters or fragments."""
    try:
        parts = urlsplit(str(url))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        return "<unparseable-url>"


class PlaybackWatcher(xbmc.Player):
    """Player that notes when a playback starts, to wake the service loop."""

    def __init__(self):
        super().__init__()
        self.started = False

    def onAVStarted(self):
        self.started = True

    def onPlayBackStarted(self):
        self.started = True


def seconds_until_track_end(current, now=None):
    """Return the seconds left in a track, or None if that is unknown.

    ``start_time`` is an ISO timestamp with a UTC offset and ``duration`` is
    in seconds. A negative result means the track should already be over.
    """
    try:
        started = datetime.fromisoformat(str(current.get("start_time")))
        if started.tzinfo is None:
            return None
        duration = float(current.get("duration"))
    except (TypeError, ValueError, AttributeError):
        return None
    if duration <= 0:
        return None
    return started.timestamp() + duration - (time.time() if now is None else now)


def next_poll_delay(current, details_retry_in=None):
    """Seconds to wait before asking the API again.

    Waits until just after the current track ends, within sane bounds. If
    the track should already be over, the change is imminent and the short
    interval is used. ``details_retry_in`` limits the wait when the track's
    rich metadata still has to be fetched again.
    """
    remaining = seconds_until_track_end(current)
    if remaining is None:
        delay = POLL_DEFAULT
    elif remaining <= 0:
        delay = POLL_MIN
    else:
        delay = min(max(remaining + TRACK_END_MARGIN, POLL_MIN), POLL_MAX)
    if details_retry_in is not None:
        delay = min(delay, max(details_retry_in, POLL_MIN))
    return delay


def _still_current(latest_state, state, client):
    """Whether the stored playback is still the one this update is for."""
    return (
        latest_state.get("mode") == "linear"
        and latest_state.get("network_key", DEFAULT_NETWORK) == client.network
        and latest_state.get("channel_key") == state.get("channel_key")
        and latest_state.get("stream_url") == state.get("stream_url")
        and latest_state.get("playback_instance_id")
        == state.get("playback_instance_id")
    )


def _playing_expected(player, expected_stream, where):
    """Whether Kodi is still playing exactly the stream of this playback."""
    try:
        playing_file = player.getPlayingFile()
    except Exception:
        return False
    if playing_file != expected_stream:
        _log(
            f"playing stream mismatch {where}: "
            f"getPlayingFile={safe_url_for_log(playing_file)!r}, "
            f"state_stream_url={safe_url_for_log(expected_stream)!r}"
        )
        return False
    return True


def _playing_item(player):
    """Return Kodi's actual current ListItem.

    Working on it gives artwork updates the best chance of propagating not
    only to the skin but also to JSON-RPC clients such as the web interface
    and Kore.
    """
    try:
        return player.getPlayingItem()
    except Exception as exc:
        _log(f"unable to get playing item: {exc!r}")
        item = xbmcgui.ListItem()
        try:
            item.setPath(player.getPlayingFile())
        except Exception as path_exc:
            _log(f"unable to set playing path: {path_exc!r}")
        return item


def background_for(thumb, state):
    """Choose the fullscreen background for a track or, without one, the channel.

    Skins scale the "fanart" slot to fill the screen, so square images are
    never handed over as they are: a screen-sized image is composed with the
    square picture centred between gradients derived from it. That applies
    to the track cover and, when a track has none, to the square channel
    image. A genuinely wide channel banner is used directly. Plain images
    remain the last resort if composing is not possible.
    """
    channel_art = state.get("channel_art") or ""
    channel_fanart = state.get("channel_fanart") or ""

    if thumb:
        return cover_fanart(thumb) or thumb
    if channel_fanart and channel_fanart != channel_art:
        return channel_fanart
    return cover_fanart(channel_art) or channel_art


def _push_background(player, item, fanart, state, client):
    """Set the background on the playing item if the playback is unchanged.

    Composing a background can take a moment, so everything is checked
    again right before Kodi is updated.
    """
    if not fanart:
        return False
    if not _still_current(load_state(), state, client):
        return False
    if not _playing_expected(player, state.get("stream_url"), "before background update"):
        return False
    item.setArt({"fanart": fanart})
    player.updateInfoTag(item)
    return True


def update_linear_metadata(client, player, state):
    """Bring Kodi's Now Playing data up to date for the stored playback.

    Returns the number of seconds until the next request makes sense, or
    None if nothing could be determined (the caller then uses its default).
    """
    channel = state.get("channel_key")
    if not channel or state.get("mode") != "linear":
        return None

    # Retry rich metadata after a transient failure, but at most once per minute.
    retry_at = state.get("track_details_retry_at", 0) or 0
    needs_details = (
        not state.get("track_details_loaded", False)
        and time.time() >= retry_at
    )
    known_track_id = None if needs_details else state.get("track_id")
    current = client.current_track(channel, known_track_id=known_track_id)

    latest_state = load_state()
    if not _still_current(latest_state, state, client):
        return None
    if not _playing_expected(player, state.get("stream_url"), "after metadata request"):
        return None
    state = latest_state
    instance_id = state.get("playback_instance_id")

    if not isinstance(current, dict) or not current.get("id"):
        # No track data for this channel. Make sure the fullscreen
        # background is at least a properly composed channel image, once.
        if not state.get("background_set"):
            item = _playing_item(player)
            if _push_background(player, item, background_for("", state), state, client):
                update_state_if_current(
                    state.get("stream_url"),
                    channel,
                    {"background_set": True},
                    playback_instance_id=instance_id,
                )
        return None

    details_pending = not state.get("track_details_loaded", False)
    if current.get("id") == state.get("track_id") and (
        not details_pending or not needs_details
    ):
        # Same track as before and nothing new to fetch.
        retry_in = (retry_at - time.time()) if details_pending else None
        return next_poll_delay(current, retry_in)

    title = (
        current.get("display_title")
        or current.get("title")
        or channel
    )
    network = state.get("network_name") or network_name(client.network)
    artist = current.get("display_artist") or network
    album = f"{network} — {state.get('channel_name') or channel}"

    item = _playing_item(player)
    tag = item.getMusicInfoTag()
    tag.setTitle(str(title))
    tag.setArtist(str(artist))
    tag.setAlbum(str(album))

    images = current.get("images")
    thumb = image_url(
        current.get("asset_url")
        or (images.get("default") if isinstance(images, dict) else "")
    )
    small_art = thumb or state.get("channel_art")
    if small_art:
        item.setArt({"thumb": small_art, "icon": small_art})

    if not _playing_expected(player, state.get("stream_url"), "before metadata update"):
        return None
    if load_state().get("playback_instance_id") != instance_id:
        return None

    # First push: title, artist and the small cover, which are available at
    # once. The background follows below because composing it takes longer;
    # until then Kodi keeps showing the previous one.
    player.updateInfoTag(item)

    details_loaded = bool(current.get("_details_loaded", False))
    updated = update_state_if_current(
        state.get("stream_url"),
        channel,
        {
            "track_id": current.get("id"),
            "track_details_loaded": details_loaded,
            "track_details_retry_at": 0 if details_loaded else time.time() + DETAILS_RETRY,
            "background_set": True,
        },
        playback_instance_id=instance_id,
    )
    if not updated:
        return None

    background_done = _push_background(
        player, item, background_for(thumb, state), state, client
    )

    _log(
        "Now Playing updated: "
        f"track_id={current.get('id')}, art={'yes' if thumb else 'no'}, "
        f"background={'yes' if background_done else 'no'}"
    )
    return next_poll_delay(current, None if details_loaded else DETAILS_RETRY)


def _confirm_start(player, network, state, confirmed):
    """Record the stream host once a playback is seen actually running.

    The plugin uses this to start the next channel of the network without
    probing the stream servers first.
    """
    instance_id = state.get("playback_instance_id")
    if not instance_id or confirmed.get("instance") == instance_id:
        return
    try:
        if player.getTime() < CONFIRM_AFTER:
            return
    except Exception:
        return
    confirm_stream_host(network, state.get("stream_url"))
    confirmed["instance"] = instance_id


def poll(player, clients, confirmed):
    """One service pass. Returns the suggested wait in seconds, or None."""
    state = load_state()

    if state.get("mode") != "linear":
        return None
    if not player.isPlayingAudio():
        return None

    expected_stream = state.get("stream_url")
    if not expected_stream:
        return None
    if not _playing_expected(player, expected_stream, "in service loop"):
        return None

    # State written by single-network releases has no network key.
    network = state.get("network_key", DEFAULT_NETWORK)
    if network not in NETWORKS:
        return None

    _confirm_start(player, network, state, confirmed)

    if network not in clients:
        clients[network] = AudioAddictClient(network)
    delay = update_linear_metadata(clients[network], player, state)

    # Right after a start the stream has not played long enough to be
    # confirmed; come back soon once instead of waiting for the track end.
    if delay is not None and confirmed.get("instance") != state.get("playback_instance_id"):
        delay = min(delay, CONFIRM_RECHECK)
    return delay


def main():
    monitor = xbmc.Monitor()
    player = PlaybackWatcher()
    # One client per network, created when a channel of it first plays.
    clients = {}
    confirmed = {}
    next_poll = 0.0
    fast_until = 0.0
    last_file = None

    while not monitor.abortRequested():
        if monitor.waitForAbort(1):
            break

        now = time.time()

        # A new playback wakes the loop at once. Besides the player
        # callbacks, a change of the playing file is checked directly, in
        # case a callback is not delivered.
        try:
            playing_file = player.getPlayingFile() if player.isPlayingAudio() else None
        except Exception:
            playing_file = None
        if playing_file != last_file:
            last_file = playing_file
            if playing_file is not None:
                player.started = True

        if player.started:
            player.started = False
            next_poll = 0.0
            fast_until = now + FAST_WINDOW

        if now < next_poll:
            continue

        delay = None
        try:
            delay = poll(player, clients, confirmed)
        except AudioAddictError as exc:
            _log(f"metadata service API error: {exc}")
        except Exception as exc:
            _log(f"metadata service error: {exc!r}")

        if delay is None:
            delay = FAST_RETRY if now < fast_until else POLL_DEFAULT
        else:
            fast_until = 0.0
        next_poll = time.time() + delay
