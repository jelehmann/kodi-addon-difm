# -*- coding: utf-8 -*-
"""Background service that refreshes linear-stream Now Playing metadata.

The service reacts to the start of a playback and fetches the first track
data at once. After that it does not poll at a fixed rate: the API reports
when a track started and how long it is, so the next request is scheduled
for shortly after the track ends.

It also keeps a channel playing: channels that Kodi queued behind the
current one are taken out of the queue, and a stream that ends by itself is
started again, a limited number of times.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import xbmc
import xbmcaddon
import xbmcgui

from resources.lib.artwork import cover_fanart
from resources.lib.client import (
    DEFAULT_NETWORK,
    NETWORKS,
    AudioAddictClient,
    AudioAddictError,
    network_name,
)
from resources.lib import sleep_timer
from resources.lib.helpers import image_url, music_listitem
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

ADDON_ID = "plugin.audio.difm"
PLUGIN_BASE = f"plugin://{ADDON_ID}/"
FULLSCREEN_WINDOW = "ActivateWindow(visualisation)"
# How long after a channel start the switch to the fullscreen view is retried.
FULLSCREEN_WAIT = 15

# Reconnecting after a stream ended by itself. An attempt fails if no server
# answers, if Kodi does not start the stream within RECONNECT_START_TIMEOUT,
# or if the stream ends again before it has played RECONNECT_STABLE seconds.
# After RECONNECT_ATTEMPTS failures in a row the service gives up.
RECONNECT_ATTEMPTS = 10
RECONNECT_DELAYS = (2, 5, 10, 15, 30)  # the last value repeats
RECONNECT_START_TIMEOUT = 20
RECONNECT_STABLE = 30
# Player callbacks and the player's own status do not change in the same
# service tick; an "ended" or "stopped" is waited for this long.
CALLBACK_GRACE = 4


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
        # A stream that ends by itself is reported as ended or as an error;
        # a stop by the user, or by the start of something else, as stopped.
        self.dropped = False
        self.stopped = False

    def onAVStarted(self):
        self.started = True

    def onPlayBackStarted(self):
        self.started = True

    def onPlayBackEnded(self):
        self.dropped = True

    def onPlayBackError(self):
        self.dropped = True

    def onPlayBackStopped(self):
        self.stopped = True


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


def _play_params(path):
    """Parameters of one of this add-on's play URLs, or None for any other path."""
    if not isinstance(path, str) or not path.startswith(PLUGIN_BASE):
        return None
    try:
        params = dict(parse_qsl(urlsplit(path).query))
    except ValueError:
        return None
    return params if params.get("action") == "play" else None


def is_stored_playback(playing_file, state):
    """Whether a path reported by Kodi is the playback described by the state.

    Normally Kodi reports the resolved stream URL. When it moves on to a
    queued item by itself it keeps reporting the add-on's own play URL
    instead; that one is accepted if it names the stored network and channel.
    """
    stream = state.get("stream_url")
    if not playing_file or not stream:
        return False
    if playing_file == stream:
        return True
    params = _play_params(playing_file)
    return (
        params is not None
        and params.get("network", DEFAULT_NETWORK)
        == state.get("network_key", DEFAULT_NETWORK)
        and bool(params.get("channel"))
        and params.get("channel") == state.get("channel_key")
    )


def _playing_expected(player, state, where):
    """Whether Kodi is still playing exactly the stream of this playback."""
    try:
        playing_file = player.getPlayingFile()
    except Exception:
        return False
    if not is_stored_playback(playing_file, state):
        _log(
            f"playing stream mismatch {where}: "
            f"getPlayingFile={safe_url_for_log(playing_file)!r}, "
            f"state_stream_url={safe_url_for_log(state.get('stream_url'))!r}"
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
    if not _playing_expected(player, state, "before background update"):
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
    if not _playing_expected(player, state, "after metadata request"):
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

    if not _playing_expected(player, state, "before metadata update"):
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


def _drop_queued_channels(state):
    """Take the other channels of this add-on out of Kodi's music queue.

    With Kodi's default "play next song automatically" a click on a channel
    queues the whole channel list. A radio stream should never end, so when
    it does, Kodi would move on to the neighbouring channel instead of
    leaving the reconnect to this service.
    """
    playlist = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
    size = playlist.size()
    position = playlist.getposition()
    if size < 2 or not 0 <= position < size:
        return
    if not is_stored_playback(playlist[position].getPath(), state):
        return

    # From the end, so that the positions still to be visited stay valid.
    removed = 0
    for index in range(size - 1, -1, -1):
        if index == position or _play_params(playlist[index].getPath()) is None:
            continue
        xbmc.executeJSONRPC(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "Playlist.Remove",
            "params": {"playlistid": xbmc.PLAYLIST_MUSIC, "position": index},
        }))
        removed += 1
    if removed:
        _log(f"Removed {removed} queued channel(s) behind the playing one")


def poll(player, clients, confirmed, session):
    """One service pass. Returns the suggested wait in seconds, or None.

    ``session`` remembers which playback was last seen running as ours, so
    that the end of a stream can be told from the end of anything else.
    """
    state = load_state()

    if state.get("mode") != "linear":
        return None
    if not player.isPlayingAudio():
        return None

    if not state.get("stream_url"):
        return None
    if not _playing_expected(player, state, "in service loop"):
        session["instance"] = None
        return None

    # State written by single-network releases has no network key.
    network = state.get("network_key", DEFAULT_NETWORK)
    if network not in NETWORKS:
        return None

    instance_id = state.get("playback_instance_id")
    session["instance"] = instance_id
    if instance_id and session.get("queue_cleared") != instance_id:
        # Once per playback, as soon as it is seen running.
        session["queue_cleared"] = instance_id
        try:
            _drop_queued_channels(state)
        except Exception as exc:
            _log(f"unable to clear the queue: {exc!r}")
        # A reconnect is not a start by the user: it returns to the
        # fullscreen view only if the channel was shown there before.
        # The switch itself is left to _open_fullscreen(): right now Kodi's
        # busy dialog of the start is usually still open, and Kodi refuses
        # to change windows while a modal dialog is.
        if not state.get("reconnected") and _fullscreen_on_play():
            session["fullscreen_for"] = instance_id
            session["fullscreen_until"] = time.time() + FULLSCREEN_WAIT

    _confirm_start(player, network, state, confirmed)

    if network not in clients:
        clients[network] = AudioAddictClient(network)
    delay = update_linear_metadata(clients[network], player, state)

    # Right after a start the stream has not played long enough to be
    # confirmed; come back soon once instead of waiting for the track end.
    if delay is not None and confirmed.get("instance") != state.get("playback_instance_id"):
        delay = min(delay, CONFIRM_RECHECK)
    return delay


def _open_fullscreen(session, now, playing_file):
    """Carry out a pending switch to the fullscreen view.

    Called every tick. Kodi refuses to change windows while a modal dialog
    is open, so the switch waits for that to close and is repeated until
    the fullscreen view is really showing, for FULLSCREEN_WAIT seconds at
    most. It is dropped when the playback is no longer the one it was meant
    for.
    """
    if not session.get("fullscreen_for"):
        return
    if (
        playing_file is None
        or session["instance"] != session["fullscreen_for"]
        or now > session["fullscreen_until"]
        or xbmc.getCondVisibility("Window.IsActive(visualisation)")
    ):
        session["fullscreen_for"] = None
        return
    if xbmc.getCondVisibility("System.HasActiveModalDialog"):
        return
    _log("Switching to the fullscreen view")
    xbmc.executebuiltin(FULLSCREEN_WINDOW)


class Reconnector:
    """Starts a channel again after its stream ended by itself.

    One job at a time, advanced once per service tick by ``step()``:

    - ``wait``: nothing plays; the next attempt is due at ``at``.
    - ``starting``: Kodi was asked to play; waiting for it to report the stream.
    - ``probation``: the stream plays again but has not yet lasted
      RECONNECT_STABLE seconds. If it ends before that, the attempt counts
      as failed, so a stream that connects and breaks off at once cannot keep
      the service reconnecting forever.

    The job is dropped without further ado as soon as the user does anything
    else: starts another channel (the stored playback changes), plays
    something different, or stops the reconnected stream.
    """

    def __init__(self, player, clients):
        self.player = player
        self.clients = clients
        self.job = None

    @property
    def active(self):
        return self.job is not None

    def begin(self, state, fullscreen, now):
        self.job = {
            "instance": state.get("playback_instance_id"),
            "channel": state.get("channel_key"),
            "network": state.get("network_key", DEFAULT_NETWORK),
            "failures": 0,
            "phase": "wait",
            "at": now + RECONNECT_DELAYS[0],
            "fullscreen": fullscreen,
        }
        _log("Stream ended by itself; reconnecting to the same channel")

    def cancel(self, why):
        if self.job is not None:
            self._cancel(why)

    def _cancel(self, why):
        _log(f"Reconnect abandoned: {why}")
        self.job = None

    def _fail(self, state, now, why):
        job = self.job
        job["failures"] += 1
        _log(f"Reconnect attempt {job['failures']}/{RECONNECT_ATTEMPTS} failed: {why}")
        if job["failures"] < RECONNECT_ATTEMPTS:
            delay = RECONNECT_DELAYS[min(job["failures"], len(RECONNECT_DELAYS) - 1)]
            job["phase"] = "wait"
            job["at"] = now + delay
            return
        self.job = None
        _log("Giving up reconnecting")
        _show_gave_up(state)

    def step(self, now, playing_file, dropped, stopped):
        """Advance the job. Returns the playback instance once it is stable."""
        job = self.job
        state = load_state()
        if (
            state.get("mode") != "linear"
            or state.get("playback_instance_id") != job["instance"]
        ):
            self._cancel("another playback was started")
            return
        ours = is_stored_playback(playing_file, state)
        if playing_file is not None and not ours:
            self._cancel("something else is playing")
            return
        job["saw_drop"] = job.get("saw_drop", False) or dropped
        job["saw_stop"] = job.get("saw_stop", False) or stopped

        if job["phase"] == "wait":
            if playing_file is None and now >= job["at"]:
                self._attempt(state, now)

        elif job["phase"] == "starting":
            if ours:
                job["phase"] = "probation"
                job["since"] = now
                job["gone_at"] = None
                job["saw_drop"] = job["saw_stop"] = False
                if job["fullscreen"]:
                    xbmc.executebuiltin(FULLSCREEN_WINDOW)
            elif (
                job["saw_drop"]
                or job["saw_stop"]
                or now - job["at"] > RECONNECT_START_TIMEOUT
            ):
                self._fail(state, now, "Kodi did not start the stream")

        elif ours:
            if now - job["since"] >= RECONNECT_STABLE:
                _log("Reconnected")
                self.job = None
                return job["instance"]
        elif job["saw_drop"]:
            self._fail(state, now, "the stream ended again")
        else:
            # Nothing plays any more. Without an "ended" from Kodi this was
            # a stop by the user, whose callback may still be on its way.
            if job["gone_at"] is None:
                job["gone_at"] = now
            if job["saw_stop"] or now - job["gone_at"] > CALLBACK_GRACE:
                self._cancel("stopped by the user")
        return None

    def _attempt(self, state, now):
        job = self.job
        network = job["network"]
        channel = job["channel"]
        if network not in NETWORKS or not channel:
            self._cancel("no channel to reconnect to")
            return

        _notify(
            state,
            _t(30050).format(attempt=job["failures"] + 1, total=RECONNECT_ATTEMPTS),
        )
        if network not in self.clients:
            self.clients[network] = AudioAddictClient(network)
        try:
            stream_url, _count = self.clients[network].resolve_stream(
                channel, require_probe=True
            )
        except AudioAddictError as exc:
            self._fail(state, time.time(), str(exc))
            return
        except Exception as exc:
            self._fail(state, time.time(), repr(exc))
            return

        # Resolving took a moment: only go on if nothing was started meanwhile.
        if self.player.isPlaying():
            self._cancel("something else is playing")
            return
        instance_id = uuid.uuid4().hex
        swapped = update_state_if_current(
            state.get("stream_url"),
            channel,
            {
                "playback_instance_id": instance_id,
                "reconnected": True,
                "stream_url": stream_url,
                "track_id": None,
                "track_details_loaded": False,
                "track_details_retry_at": 0,
                "background_set": False,
            },
            playback_instance_id=job["instance"],
        )
        if not swapped:
            self._cancel("another playback was started")
            return

        job["instance"] = instance_id
        job["phase"] = "starting"
        job["at"] = time.time()
        job["saw_drop"] = job["saw_stop"] = False
        self.player.play(
            stream_url,
            music_listitem(
                channel_name=state.get("channel_name") or channel,
                stream_url=stream_url,
                channel_art=state.get("channel_art") or "",
                channel_fanart=state.get("channel_fanart") or "",
                network_name=state.get("network_name") or network_name(network),
            ),
        )


def _t(string_id):
    return xbmcaddon.Addon(ADDON_ID).getLocalizedString(string_id)


def _fullscreen_on_play():
    """The user's setting, read afresh so that a change applies at once."""
    return xbmcaddon.Addon(ADDON_ID).getSetting("fullscreen_on_play") == "true"


def _heading(state):
    return state.get("network_name") or network_name(
        state.get("network_key", DEFAULT_NETWORK)
    )


def _notify(state, message):
    xbmcgui.Dialog().notification(
        _heading(state), message, xbmcgui.NOTIFICATION_WARNING, 4000, False
    )


def _show_gave_up(state):
    """Tell the user that reconnecting was given up.

    The dialog stays until it is dismissed, so it runs in a thread of its
    own and the service keeps working behind it.
    """
    heading = _heading(state)
    message = _t(30051).format(
        channel=state.get("channel_name") or state.get("channel_key") or "",
        total=RECONNECT_ATTEMPTS,
    )
    threading.Thread(
        target=lambda: xbmcgui.Dialog().ok(heading, message),
        daemon=True,
    ).start()


def main():
    monitor = xbmc.Monitor()
    player = PlaybackWatcher()
    # One client per network, created when a channel of it first plays.
    clients = {}
    confirmed = {}
    session = {
        "instance": None,
        "queue_cleared": None,
        "fullscreen": False,
        "dropped_at": 0.0,
    }
    reconnector = Reconnector(player, clients)
    countdown = sleep_timer.FullscreenCountdown()
    next_poll = 0.0
    fast_until = 0.0
    last_file = None

    while not monitor.abortRequested():
        if monitor.waitForAbort(1):
            break

        now = time.time()
        dropped, player.dropped = player.dropped, False
        stopped, player.stopped = player.stopped, False
        if dropped:
            session["dropped_at"] = now

        # A new playback wakes the loop at once. Besides the player
        # callbacks, a change of the playing file is checked directly, in
        # case a callback is not delivered.
        try:
            playing_file = player.getPlayingFile() if player.isPlaying() else None
        except Exception:
            playing_file = None
        if playing_file != last_file:
            last_file = playing_file
            if playing_file is not None:
                player.started = True
                # Whether this is ours is for the next poll to find out.
                session["instance"] = None

        if sleep_timer.due(now):
            sleep_timer.clear()
            # Only the add-on's own playback is stopped. The stop arrives as
            # onPlayBackStopped, which is never reconnected; a reconnect
            # still under way is dropped as well.
            reconnector.cancel("sleep timer ran out")
            session["instance"] = None
            session["dropped_at"] = 0.0
            if is_stored_playback(playing_file, load_state()):
                _log("Sleep timer ran out; stopping playback")
                player.stop()
            else:
                _log("Sleep timer ran out; nothing of ours is playing")
        try:
            countdown.update(now)
        except Exception as exc:
            _log(f"sleep timer countdown error: {exc!r}")

        try:
            if reconnector.active:
                # The job consumes the callbacks itself. Once it is over,
                # only a playback it brought back counts as ours again, so
                # that giving up is final.
                session["dropped_at"] = 0.0
                session["instance"] = reconnector.step(
                    now, playing_file, dropped, stopped
                )
            elif playing_file is not None:
                if session["instance"]:
                    session["fullscreen"] = xbmc.getCondVisibility(
                        "Window.IsActive(visualisation)"
                    )
            elif session["instance"] and now - session["dropped_at"] <= CALLBACK_GRACE:
                # Our stream ended although nobody stopped it.
                session["dropped_at"] = 0.0
                state = load_state()
                if (
                    state.get("mode") == "linear"
                    and state.get("playback_instance_id") == session["instance"]
                ):
                    reconnector.begin(state, session["fullscreen"], now)
                session["instance"] = None
        except Exception as exc:
            _log(f"reconnect error: {exc!r}")

        try:
            _open_fullscreen(session, now, playing_file)
        except Exception as exc:
            _log(f"fullscreen switch error: {exc!r}")

        if player.started:
            player.started = False
            next_poll = 0.0
            fast_until = now + FAST_WINDOW

        if now < next_poll:
            continue

        delay = None
        try:
            delay = poll(player, clients, confirmed, session)
        except AudioAddictError as exc:
            _log(f"metadata service API error: {exc}")
        except Exception as exc:
            _log(f"metadata service error: {exc!r}")

        if delay is None:
            delay = FAST_RETRY if now < fast_until else POLL_DEFAULT
        else:
            fast_until = 0.0
        next_poll = time.time() + delay

    # Kodi is closing or the add-on is being updated: do not leave a
    # countdown behind that nobody updates any more.
    try:
        countdown.update(off=True)
    except Exception as exc:
        _log(f"sleep timer countdown error: {exc!r}")
