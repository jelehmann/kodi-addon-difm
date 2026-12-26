# -*- coding: utf-8 -*-
"""Kodi directory/plugin logic for the add-on, started from default.py.

The top level lists the AudioAddict networks; everything below it carries
the chosen network as the ``network`` URL parameter.
"""
from __future__ import annotations

import uuid

import sys
from urllib.parse import urlencode, parse_qsl

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

from resources.lib.client import (
    DEFAULT_NETWORK,
    NETWORKS,
    AudioAddictClient,
    AudioAddictError,
    network_name,
)
from resources.lib.helpers import channel_images, image_url, music_listitem
from resources.lib.state import save_state

ADDON_ID = "plugin.audio.difm"
ADDON = xbmcaddon.Addon(ADDON_ID)
HANDLE = int(sys.argv[1])
BASE_URL = sys.argv[0]

# Network of the current invocation, set by run() from the URL. URLs without
# the parameter (bookmarks from single-network releases) mean DI.FM.
NETWORK = DEFAULT_NETWORK


def t(string_id):
    """Return a localized add-on string."""
    return ADDON.getLocalizedString(string_id)


def log(msg, level=xbmc.LOGDEBUG):
    xbmc.log(f"[plugin.audio.difm] {msg}", level)


def title():
    """Dialog/notification heading: the current network's name."""
    return network_name(NETWORK)


def url_for(action, **kwargs):
    p = {"action": action, "network": NETWORK}
    p.update(kwargs)
    return BASE_URL + "?" + urlencode(p)


def add_folder(label, action, art=None, **kwargs):
    li = xbmcgui.ListItem(label=label)
    if art:
        li.setArt({"thumb": art, "icon": art})
    xbmcplugin.addDirectoryItem(
        HANDLE, url_for(action, **kwargs), li, isFolder=True
    )


def add_action(label, action, **kwargs):
    xbmcplugin.addDirectoryItem(
        HANDLE,
        url_for(action, **kwargs),
        xbmcgui.ListItem(label=label),
        isFolder=False,
    )


def by_name(item):
    """Sort key that tolerates missing or non-text names."""
    return str(item.get("name") or "").lower()


def add_channel(channel, favorite_ids=None):
    key = channel.get("key")
    if not isinstance(key, str) or not key:
        return
    cid = str(channel.get("id")) if channel.get("id") is not None else ""
    name = str(channel.get("name") or key)

    art, fanart = channel_images(channel)

    li = xbmcgui.ListItem(label=name)
    if art or fanart:
        li.setArt({
            "thumb": art or "",
            "icon": art or "",
            "fanart": fanart or art or "",
        })

    tag = li.getMusicInfoTag()
    tag.setTitle(name)
    tag.setArtist(title())
    li.setProperty("IsPlayable", "true")

    if cid and favorite_ids is not None:
        isfav = str(cid) in favorite_ids
        favlabel = t(30042) if isfav else t(30041)
        favaction = "favorite_remove" if isfav else "favorite_add"
        li.addContextMenuItems([
            (
                favlabel,
                f'RunPlugin({url_for(favaction, channel_id=str(cid))})'
            )
        ])

    xbmcplugin.addDirectoryItem(
        HANDLE,
        url_for(
            "play",
            channel=key,
            channel_name=name,
            channel_art=art or "",
            channel_fanart=fanart or art or "",
        ),
        li,
        isFolder=False,
    )


def finish(content=None):
    if content:
        xbmcplugin.setContent(HANDLE, content)
    xbmcplugin.endOfDirectory(
        HANDLE, succeeded=True, cacheToDisc=False
    )


def root(client):
    """Top level: a folder per AudioAddict network, the sleep timer, the settings."""
    for network in client.networks():
        add_folder(network["name"], "network", network=network["key"])
    add_action(t(30060), "sleep_timer")
    add_action(t(30013), "settings")
    finish()


def network_menu(client):
    """Menu of one network. Sections it does not offer are left out."""
    try:
        available = {f.get("key") for f in client.channel_filters()}
    except AudioAddictError as exc:
        log(f"Unable to retrieve sections: {exc}")
        available = {"popular"}

    add_folder(t(30010), "all")
    add_folder(t(30011), "styles")
    add_folder(t(30012), "favorites")
    if "popular" in available:
        add_folder(t(30014), "filter", filter_key="popular")
    if "new" in available:
        add_folder(t(30015), "filter", filter_key="new")
    finish()


def favorite_ids(client):
    try:
        return client.favorite_channel_ids()
    except AudioAddictError as exc:
        log(f"Unable to retrieve favorites: {exc}", xbmc.LOGDEBUG)
        return None


def list_filter(client, key):
    target = next(
        (f for f in client.channel_filters() if f.get("key") == key),
        None,
    )
    if not target:
        raise AudioAddictError(t(30035))

    favs = favorite_ids(client)
    for c in sorted(
        target.get("channels") or [],
        key=by_name,
    ):
        add_channel(c, favs)
    finish("songs")


def list_styles(client):
    fs = [
        f for f in client.channel_filters()
        if f.get("genre") is True and f.get("display", True)
    ]
    def position(item):
        value = item.get("position")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        return 999

    fs.sort(key=lambda f: (position(f), by_name(f)))
    for f in fs:
        add_folder(
            str(f.get("name") or f.get("key") or ""),
            "style",
            art=image_url((f.get("images") or {}).get("compact")),
            filter_id=str(f.get("id")),
        )
    finish()


def list_style(client, filter_id):
    target = next(
        (
            f for f in client.channel_filters()
            if str(f.get("id")) == str(filter_id)
        ),
        None,
    )
    if not target:
        raise AudioAddictError(t(30034))

    favs = favorite_ids(client)
    for c in sorted(
        target.get("channels") or [],
        key=by_name,
    ):
        add_channel(c, favs)
    finish("songs")


def list_favorites(client):
    channels = client.favorite_channels()
    favs = {
        str(c["id"])
        for c in channels
        if c.get("id") is not None
    }

    if not channels:
        add_action(t(30043), "noop")
    else:
        for c in sorted(
            channels,
            key=by_name,
        ):
            add_channel(c, favs)
    finish("songs")


def change_favorite(client, channel_id, add):
    # Channel ids are numeric; anything else cannot come from our own menus.
    if not channel_id or not str(channel_id).isdigit():
        raise AudioAddictError(t(30036))

    if add:
        client.add_favorite(int(channel_id))
        msg = t(30044)
    else:
        client.remove_favorite(int(channel_id))
        msg = t(30045)

    xbmcgui.Dialog().notification(
        title(),
        msg,
        xbmcgui.NOTIFICATION_INFO,
        1600,
        False,
    )
    xbmc.executebuiltin("Container.Refresh")


def play_linear(
    client,
    channel,
    channel_name="",
    channel_art="",
    channel_fanart="",
):
    if not channel:
        raise AudioAddictError(t(30037))

    stream_url, count = client.resolve_stream(channel)

    # Start playback immediately once the stream is resolved. Track metadata
    # is optional and is populated asynchronously by the background service.
    name = channel_name or channel
    li = music_listitem(
        channel_name=name,
        stream_url=stream_url,
        channel_art=channel_art,
        channel_fanart=channel_fanart,
        network_name=client.network_name,
    )
    li.setProperty("IsPlayable", "true")

    save_state({
        "playback_instance_id": uuid.uuid4().hex,
        "track_details_loaded": False,
        "track_details_retry_at": 0,
        "mode": "linear",
        "network_key": client.network,
        "network_name": client.network_name,
        "channel_key": channel,
        "channel_name": name,
        "stream_url": stream_url,
        "channel_art": channel_art or "",
        "channel_fanart": channel_fanart or channel_art or "",
        "track_id": None,
    })

    log(f"Resolved channel using one of {count} server(s)")
    xbmcplugin.setResolvedUrl(HANDLE, True, li)


def run():
    params = (
        dict(parse_qsl(sys.argv[2][1:]))
        if len(sys.argv) > 2 and sys.argv[2]
        else {}
    )
    action = params.get("action", "root")

    global NETWORK
    requested = params.get("network", DEFAULT_NETWORK)

    try:
        if requested not in NETWORKS:
            raise AudioAddictError(t(30039))
        NETWORK = requested

        if action == "settings":
            # A plain action item: nothing is listed, so the user stays in
            # the menu they came from instead of landing in an empty folder.
            ADDON.openSettings()
            return

        if action == "sleep_timer":
            # Also a plain action item. Imported here because only this
            # action needs it.
            from resources.lib.sleep_timer import show_dialog

            show_dialog()
            return

        if action == "noop":
            finish()
            return

        client = AudioAddictClient(NETWORK)

        if action == "root":
            if not client.has_credentials():
                xbmcgui.Dialog().ok(
                    ADDON.getAddonInfo("name"),
                    t(30030),
                )
                ADDON.openSettings()
                # Read the settings afresh: show the networks if the account
                # is configured now, otherwise leave without an empty list.
                client = AudioAddictClient(NETWORK)
                if not client.has_credentials():
                    xbmcplugin.endOfDirectory(
                        HANDLE, succeeded=False, cacheToDisc=False
                    )
                    return
            root(client)

        elif action == "network":
            network_menu(client)
        elif action == "all":
            list_filter(client, "default")
        elif action == "styles":
            list_styles(client)
        elif action == "style":
            list_style(client, params.get("filter_id", ""))
        elif action == "favorites":
            list_favorites(client)
        elif action == "filter":
            list_filter(client, params.get("filter_key", ""))
        elif action == "favorite_add":
            change_favorite(
                client, params.get("channel_id"), True
            )
        elif action == "favorite_remove":
            change_favorite(
                client, params.get("channel_id"), False
            )
        elif action == "play":
            play_linear(
                client,
                params.get("channel", ""),
                params.get("channel_name", ""),
                params.get("channel_art", ""),
                params.get("channel_fanart", ""),
            )
        else:
            raise AudioAddictError(t(30038))

    except AudioAddictError as exc:
        log(str(exc), xbmc.LOGDEBUG)
        xbmcgui.Dialog().ok(title(), str(exc))
        try:
            xbmcplugin.endOfDirectory(
                HANDLE, succeeded=False, cacheToDisc=False
            )
        except Exception as end_exc:
            log(f"Unable to close failed directory: {end_exc!r}", xbmc.LOGDEBUG)

    except Exception as exc:
        log(f"Unhandled error: {exc!r}", xbmc.LOGDEBUG)
        xbmcgui.Dialog().ok(title(), t(30031))
        try:
            xbmcplugin.endOfDirectory(
                HANDLE, succeeded=False, cacheToDisc=False
            )
        except Exception as end_exc:
            log(f"Unable to close failed directory: {end_exc!r}", xbmc.LOGDEBUG)
