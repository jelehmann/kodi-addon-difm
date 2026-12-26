# -*- coding: utf-8 -*-
"""AudioAddict/DI.FM API client used by the Kodi add-on.

The V1 client deliberately exposes only the functionality required by the
linear radio experience: authentication, channel discovery, favourites,
Now Playing metadata and Premium stream resolution.

Interactive routine/vote/skip endpoints explored during development are
intentionally not part of the V1 code path.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit, urljoin

import time

import requests
import xbmc
import xbmcaddon
import xbmcvfs
import hashlib
import socket
import ipaddress

from resources.lib.state import take_confirmed_stream_host

ADDON_ID = "plugin.audio.difm"

# How long the channel catalogue of a network is reused before it is fetched
# again. Browsing loads the same large document for every menu and list.
CATALOGUE_TTL = 300


class AudioAddictError(RuntimeError):
    """Expected API/network error suitable for presentation to the user."""


DEFAULT_NETWORK = "di"

# The AudioAddict networks this add-on can talk to. The listen hosts are
# fixed here on purpose: playlist requests carry the listen key, so they are
# only ever sent to these hosts, never to a host named by an API response.
NETWORKS = {
    "di":               {"name": "DI.FM",                       "listen_host": "listen.di.fm"},
    "radiotunes":       {"name": "RadioTunes",                  "listen_host": "listen.radiotunes.com"},
    "rockradio":        {"name": "RockRadio",                   "listen_host": "listen.rockradio.com"},
    "jazzradio":        {"name": "JazzRadio",                   "listen_host": "listen.jazzradio.com"},
    "classicalradio":   {"name": "ClassicalRadio",              "listen_host": "listen.classicalradio.com"},
    "zenradio":         {"name": "ZenRadio",                    "listen_host": "listen.zenradio.com"},
}


def network_name(key):
    """Return the display name of a known network key."""
    return NETWORKS.get(key, NETWORKS[DEFAULT_NETWORK])["name"]


class AudioAddictClient:
    """Small synchronous client for one network of the AudioAddict API."""

    API = "https://api.audioaddict.com/v1"

    # Client credentials required as HTTP Basic auth by the member_sessions
    # endpoint. This is not the user's account credential. The API answers
    # "HTTP Basic: Access denied" (401) to the former "streams" pair before
    # it even looks at the member's email/password.
    BASIC_USER = "ephemeron"
    BASIC_PASSWORD = "dayeiph0ne@pp"

    # The keys are the values stored by the "quality" setting; the labels
    # shown to the user are strings 30004-30006.
    QUALITY_MAP = {
        "Medium": "premium_medium",  # AAC-HE 64 kb/s
        "High": "premium",           # AAC 128 kb/s
        "Ultra": "premium_high",     # MP3 320 kb/s
    }

    def __init__(self, network=DEFAULT_NETWORK):
        if network not in NETWORKS:
            raise AudioAddictError(f"Unknown AudioAddict network: {network!r}")
        self.network = network
        self.network_name = NETWORKS[network]["name"]
        self.listen_host = NETWORKS[network]["listen_host"]
        self.addon = xbmcaddon.Addon(ADDON_ID)
        profile = xbmcvfs.translatePath(self.addon.getAddonInfo("profile"))
        os.makedirs(profile, exist_ok=True)

        self.session_path = Path(profile) / "session.json"
        self.catalogue_dir = Path(profile) / "catalogue"
        self.http = requests.Session()
        version = self.addon.getAddonInfo("version")
        self.http.headers.update({
            "User-Agent": f"Kodi DI.FM/{version}",
            "Accept": "application/json, */*",
        })
        self._session = self._load_session()

    def _t(self, string_id):
        """Return a localized add-on string."""
        return self.addon.getLocalizedString(string_id)

    @staticmethod
    def _log(message, level=xbmc.LOGDEBUG):
        xbmc.log(f"[plugin.audio.difm] {message}", level)


    @staticmethod
    def _safe_url_for_log(url):
        """Return a URL representation without query parameters or fragments."""
        try:
            parts = urlsplit(str(url))
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        except Exception:
            return "<unparseable-url>"


    @staticmethod
    def _is_public_stream_url(url):
        """Reject local, private or malformed playlist destinations.

        All resolved DNS addresses must be globally routable. DNS can change
        between this check and playback, so this is defense in depth rather
        than a guarantee against DNS rebinding.
        """
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() not in ("http", "https"):
                return False
            if not parsed.hostname or parsed.username or parsed.password:
                return False
            hostname = parsed.hostname.rstrip(".").lower()
            try:
                address = ipaddress.ip_address(hostname)
            except ValueError:
                address = None
            if address is not None:
                return address.is_global
            if hostname in ("localhost",) or hostname.endswith(
                (".localhost", ".local", ".internal", ".test", ".invalid")
            ):
                return False
            port = parsed.port  # Also rejects malformed ports.
            if port is None:
                port = 443 if parsed.scheme.lower() == "https" else 80
            results = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            if not results:
                return False
            return all(
                ipaddress.ip_address(result[4][0]).is_global
                for result in results
            )
        except (ValueError, OSError, TypeError):
            return False

    def _probe_stream_with_redirects(self, url):
        """Probe a stream, validating every HTTP redirect before following."""
        current = url
        for _ in range(4):
            if not self._is_public_stream_url(current):
                raise ValueError("Untrusted stream destination")
            response = self.http.get(
                current,
                headers={"Icy-MetaData": "1"},
                allow_redirects=False,
                stream=True,
                timeout=(2, 2),
            )
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location")
                response.close()
                if not location:
                    raise ValueError("Stream redirect without destination")
                current = urljoin(current, location)
                continue
            return response, current
        raise ValueError("Too many stream redirects")

    def has_credentials(self):
        """Whether account credentials are configured in Kodi settings."""
        return bool(
            self.addon.getSetting("email").strip()
            and self.addon.getSetting("password")
        )

    def _credentials_fingerprint(self):
        email = self.addon.getSetting("email").strip().lower()
        password = self.addon.getSetting("password")
        value = f"{email}\0{password}".encode("utf-8")
        return hashlib.sha256(value).hexdigest()


    def _read_store(self):
        """Read the session cache, normalised to the per-network layout.

        Layout: ``{"credentials_fingerprint", "listen_key", "sessions":
        {network: {"user_id", "session_key"}}}``. The listen key belongs to
        the member and works on every network; session keys are only valid
        on the network that issued them. A cache written by releases before
        multi-network support (one flat DI.FM session) is converted.
        """
        empty = {"credentials_fingerprint": None, "listen_key": None, "sessions": {}}
        try:
            if not self.session_path.exists():
                return empty
            data = json.loads(self.session_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return empty
            if isinstance(data.get("sessions"), dict):
                sessions = {
                    key: value
                    for key, value in data["sessions"].items()
                    if key in NETWORKS
                    and isinstance(value, dict)
                    and value.get("session_key")
                    and value.get("user_id")
                }
                return {
                    "credentials_fingerprint": data.get("credentials_fingerprint"),
                    "listen_key": data.get("listen_key"),
                    "sessions": sessions,
                }
            if data.get("session_key") and data.get("user_id"):
                return {
                    "credentials_fingerprint": data.get("credentials_fingerprint"),
                    "listen_key": data.get("listen_key"),
                    "sessions": {
                        DEFAULT_NETWORK: {
                            "user_id": data["user_id"],
                            "session_key": data["session_key"],
                        }
                    },
                }
        except Exception as exc:
            self._log(f"Unable to read session cache: {exc}")
        return empty

    def _write_json_atomic(self, path, payload):
        """Write JSON through a temporary file created with private permissions."""
        temp_path = None
        try:
            fd, name = tempfile.mkstemp(
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
            )
            temp_path = Path(name)

            # mkstemp() creates the file with mode 0600 on POSIX, so session
            # and listen keys are never briefly exposed before a chmod.
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())

            os.replace(temp_path, path)
            temp_path = None
        finally:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception:
                    pass

    def _write_store(self, store):
        """Persist the session cache atomically with private permissions."""
        try:
            self._write_json_atomic(self.session_path, store)
        except Exception as exc:
            self._log(
                f"Unable to save session cache: {exc}",
                xbmc.LOGDEBUG,
            )

    def _load_session(self):
        """Load this network's cached session from the add-on profile."""
        store = self._read_store()
        session = store["sessions"].get(self.network)
        if not session or not store.get("listen_key"):
            return None
        return {
            "user_id": session["user_id"],
            "session_key": session["session_key"],
            "listen_key": store["listen_key"],
            "credentials_fingerprint": store.get("credentials_fingerprint"),
        }

    def _save_session(self, data):
        """Store a successful login for this network.

        The cache is re-read first so that sessions another process stored
        for other networks in the meantime are kept. Sessions belonging to
        different account credentials are dropped.
        """
        store = self._read_store()
        if store.get("credentials_fingerprint") != data.get("credentials_fingerprint"):
            store = {"sessions": {}}
        store["credentials_fingerprint"] = data.get("credentials_fingerprint")
        store["listen_key"] = data.get("listen_key")
        store["sessions"][self.network] = {
            "user_id": data.get("user_id"),
            "session_key": data.get("session_key"),
        }
        self._write_store(store)
        self._session = data

    def _clear_session(self, forget_listen_key=False):
        """Forget this network's session; account credentials are retained.

        Sessions of other networks stay valid. The listen key is kept unless
        ``forget_listen_key`` is set, which is used when a listen host has
        rejected it.
        """
        self._session = None
        try:
            store = self._read_store()
            store["sessions"].pop(self.network, None)
            if forget_listen_key:
                store["listen_key"] = None
            if store["sessions"] or store.get("listen_key"):
                self._write_store(store)
            elif self.session_path.exists():
                self.session_path.unlink()
        except Exception as exc:
            self._log(
                f"Unable to update session cache: {exc}",
                xbmc.LOGDEBUG,
            )

    def _listen_key(self):
        """Return the member's listen key, signing in only if none is cached.

        Any network's login yields the same listen key, so playing a channel
        on another network does not need a further sign-in.
        """
        store = self._read_store()
        if (
            store.get("listen_key")
            and store.get("credentials_fingerprint") == self._credentials_fingerprint()
        ):
            return store["listen_key"]
        return self._ensure_session()["listen_key"]

    def _login(self):
        """Create and cache a fresh AudioAddict member session."""
        email = self.addon.getSetting("email").strip()
        password = self.addon.getSetting("password")

        if not email or not password:
            raise AudioAddictError(self._t(30100))

        url = f"{self.API}/{self.network}/member_sessions"
        try:
            response = self.http.post(
                url,
                json={
                    "member_session": {
                        "username": email,
                        "password": password,
                    }
                },
                auth=(self.BASIC_USER, self.BASIC_PASSWORD),
                timeout=20,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise AudioAddictError(self._t(30101))

        if response.status_code == 429:
            retry = response.headers.get("Retry-After")
            message = self._t(30102)
            if retry:
                message = f"{message} {self._t(30103).format(retry=retry)}"
            raise AudioAddictError(message)

        if response.status_code == 422:
            # The API's answer to a wrong email or password.
            raise AudioAddictError(self._t(30113))

        if response.status_code not in (200, 201):
            raise AudioAddictError(
                self._t(30104).format(code=response.status_code)
            )

        try:
            body = response.json()
        except ValueError:
            raise AudioAddictError(self._t(30105))

        if not isinstance(body, dict):
            raise AudioAddictError(self._t(30105))

        member = (
            body.get("member")
            if isinstance(body.get("member"), dict)
            else {}
        )
        data = {
            "user_id": body.get("member_id"),
            "session_key": body.get("key"),
            "listen_key": member.get("listen_key"),
        }

        if not all(
            (
                data["user_id"],
                data["session_key"],
                data["listen_key"],
            )
        ):
            raise AudioAddictError(self._t(30106))

        data["credentials_fingerprint"] = self._credentials_fingerprint()

        self._save_session(data)
        self._log(f"New AudioAddict session created and cached ({self.network})")
        return data

    def _ensure_session(self):
        """Reuse a cached session only for the currently configured credentials."""

        fingerprint = self._credentials_fingerprint()

        if (
            self._session
            and self._session.get("session_key")
            and self._session.get("credentials_fingerprint") == fingerprint
        ):
            return self._session

        if self._session:
            self._clear_session()

        return self._login()

    def _get(self, path, authenticated=True, timeout=20):
        """GET JSON, retrying once after an expired authenticated session."""
        headers = {}

        if authenticated:
            session = self._ensure_session()
            headers["X-Session-Key"] = session["session_key"]

        url = (
            path
            if path.startswith("http")
            else f"{self.API}/{self.network}{path}"
        )

        try:
            response = self.http.get(
                url,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise AudioAddictError(self._t(30107))

        if authenticated and response.status_code in (401, 403):
            self._clear_session()
            session = self._login()
            headers["X-Session-Key"] = session["session_key"]
            try:
                response = self.http.get(
                    url,
                    headers=headers,
                    timeout=timeout,
                    allow_redirects=False,
                )
            except requests.RequestException:
                raise AudioAddictError(self._t(30107))

        if response.status_code != 200:
            raise AudioAddictError(
                self._t(30108).format(code=response.status_code)
            )

        try:
            return response.json()
        except ValueError:
            raise AudioAddictError(self._t(30109))

    def _write(self, method, path, payload=None):
        """Authenticated write request used for favourite synchronisation."""
        session = self._ensure_session()
        url = f"{self.API}/{self.network}{path}"
        headers = {"X-Session-Key": session["session_key"]}

        try:
            response = self.http.request(
                method,
                url,
                headers=headers,
                json=payload,
                timeout=20,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise AudioAddictError(self._t(30107))

        if response.status_code in (401, 403):
            self._clear_session()
            session = self._login()
            headers["X-Session-Key"] = session["session_key"]
            try:
                response = self.http.request(
                    method,
                    url,
                    headers=headers,
                    json=payload,
                    timeout=20,
                    allow_redirects=False,
                )
            except requests.RequestException:
                raise AudioAddictError(self._t(30107))

        if response.status_code not in (200, 201, 204):
            raise AudioAddictError(
                self._t(30108).format(code=response.status_code)
            )

        if not response.content:
            return None

        try:
            return response.json()
        except ValueError:
            return None

    def networks(self):
        """Return the available networks as ``[{"key", "name"}]``.

        Names and the active flag come from the API; only networks known to
        this add-on are offered. If the list cannot be fetched, the built-in
        table is used so that browsing still works.
        """
        try:
            listed = self._get(f"{self.API}/networks", authenticated=False)
        except AudioAddictError as exc:
            self._log(f"Unable to retrieve the network list: {exc}")
            listed = None

        result = []
        for item in listed if isinstance(listed, list) else []:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            if key in NETWORKS and item.get("active", True):
                result.append({
                    "key": key,
                    "name": str(item.get("name") or NETWORKS[key]["name"]),
                })

        if not result:
            result = [
                {"key": key, "name": value["name"]}
                for key, value in NETWORKS.items()
            ]
        return result

    def _catalogue(self, name):
        """Return a public catalogue list, cached briefly in the profile.

        ``/channel_filters`` and ``/channels`` answer without a session and
        are identical for every member, so they need no sign-in and can be
        reused for a few minutes. A copy that is too old is still used when
        the API cannot be reached. Anything that is not a list is rejected
        and never cached.
        """
        cache_path = self.catalogue_dir / f"{self.network}_{name}.json"
        cached = None
        try:
            if cache_path.exists():
                stored = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(stored, dict) and isinstance(stored.get("data"), list):
                    cached = stored["data"]
                    age = time.time() - float(stored.get("saved_at", 0))
                    if 0 <= age < CATALOGUE_TTL:
                        return cached
        except Exception as exc:
            self._log(f"Unable to read catalogue cache: {exc}")
            cached = None

        try:
            data = self._get(f"/{name}", authenticated=False)
            if not isinstance(data, list):
                raise AudioAddictError(self._t(30109))
        except AudioAddictError:
            if cached is not None:
                self._log(f"Using an expired {name} catalogue; refresh failed")
                return cached
            raise

        try:
            os.makedirs(self.catalogue_dir, exist_ok=True)
            self._write_json_atomic(
                cache_path, {"saved_at": time.time(), "data": data}
            )
        except Exception as exc:
            self._log(f"Unable to write catalogue cache: {exc}")
        return data

    def channel_filters(self):
        """Return the network's navigation filters with their channels.

        The result is normalised: only dict entries are kept, and every
        filter carries a ``channels`` list of dicts, so callers do not have
        to defend against malformed API data.
        """
        filters = []
        for item in self._catalogue("channel_filters"):
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            channels = entry.get("channels")
            entry["channels"] = [
                channel
                for channel in (channels if isinstance(channels, list) else [])
                if isinstance(channel, dict)
            ]
            filters.append(entry)
        return filters

    def favorite_channel_ids(self):
        """Return the current user's favourite channel IDs on this network."""
        session = self._ensure_session()
        favourites = self._get(
            f"/members/{session['user_id']}/favorites/channels"
        )
        ids = set()

        for item in favourites if isinstance(favourites, list) else []:
            if not isinstance(item, dict):
                continue
            channel_id = item.get("channel_id", item.get("id"))
            if channel_id is not None:
                ids.add(str(channel_id))

        return ids

    def favorite_channels(self):
        """Return rich channel objects for the user's favourites."""
        ids = self.favorite_channel_ids()
        channels = self._catalogue("channels")
        by_id = {
            str(channel.get("id")): channel
            for channel in channels
            if isinstance(channel, dict) and channel.get("id") is not None
        }
        return [
            by_id[channel_id]
            for channel_id in ids
            if channel_id in by_id
        ]

    def add_favorite(self, channel_id):
        """Synchronise a newly-added favourite to the AudioAddict account."""
        session = self._ensure_session()
        return self._write(
            "POST",
            (
                f"/members/{session['user_id']}"
                f"/favorites/channel/{channel_id}"
            ),
            {"id": channel_id},
        )

    def remove_favorite(self, channel_id):
        """Synchronise favourite removal to the AudioAddict account."""
        session = self._ensure_session()
        return self._write(
            "DELETE",
            (
                f"/members/{session['user_id']}"
                f"/favorites/channel/{channel_id}"
            ),
        )

    def current_track(self, channel_key, known_track_id=None):
        """Return Now Playing metadata for one linear channel.

        The lightweight `/currently_playing` response is always sufficient to
        detect a track change.  Rich `/tracks/{id}` metadata is fetched only
        when the track differs from ``known_track_id`` (or when no known ID is
        supplied, as during initial playback).
        """
        try:
            # Both metadata endpoints answer without a session. Not signing
            # in here keeps the background service from creating a session
            # on every network the user merely listens to.
            now_playing = self._get("/currently_playing", authenticated=False)
        except AudioAddictError as exc:
            self._log(
                f"Unable to retrieve currently playing metadata: {exc}",
                xbmc.LOGDEBUG,
            )
            return None

        if not isinstance(now_playing, list):
            return None

        for item in now_playing:
            if not (
                isinstance(item, dict)
                and item.get("channel_key") == channel_key
            ):
                continue

            track = item.get("track")
            if not isinstance(track, dict):
                return None

            result = dict(track)
            result["channel_id"] = item.get("channel_id")

            track_id = track.get("id")
            result["_details_loaded"] = bool(track_id and track_id == known_track_id)
            if track_id and track_id != known_track_id:
                try:
                    details = self._get(f"/tracks/{track_id}", authenticated=False)
                    if isinstance(details, dict):
                        result.update(details)
                        result["_details_loaded"] = True
                except AudioAddictError as exc:
                    # Basic Now Playing metadata is still useful if the
                    # secondary rich-track lookup fails.
                    self._log(
                        f"Unable to retrieve detailed metadata for track "
                        f"{track_id}: {exc}",
                        xbmc.LOGDEBUG,
                    )

            return result

        return None

    def _quality_variant(self):
        quality = self.addon.getSetting("quality") or "Ultra"
        return self.QUALITY_MAP.get(quality, "premium_high")

    def _fetch_playlist(self, url):
        """Fetch a PLS playlist, allowing only same-origin HTTPS redirects.

        The PLS URL contains a listen key. Never forward that URL to a
        different origin via an automatic HTTP redirect.
        """
        initial = urlsplit(url)
        current = url
        for _ in range(4):
            response = self.http.get(current, timeout=15, allow_redirects=False)
            if response.status_code not in (301, 302, 303, 307, 308):
                return response
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise ValueError("Playlist redirect without destination")
            candidate = urljoin(current, location)
            parsed = urlsplit(candidate)
            if (parsed.scheme != "https" or parsed.netloc != initial.netloc
                    or parsed.username or parsed.password):
                raise ValueError("Unsafe playlist redirect")
            current = candidate
        raise ValueError("Too many playlist redirects")

    def _playlist_servers(self, channel_key):
        """Resolve the PLS playlist for the selected Premium quality."""
        variant = self._quality_variant()

        def fetch():
            url = (
                f"https://{self.listen_host}/{variant}/"
                f"{quote(channel_key)}.pls"
                f"?listen_key={quote(self._listen_key())}"
            )
            try:
                return self._fetch_playlist(url)
            except (requests.RequestException, ValueError):
                raise AudioAddictError(self._t(30110))

        response = fetch()
        if response.status_code in (401, 403):
            # The cached listen key was rejected: sign in again once.
            response.close()
            self._clear_session(forget_listen_key=True)
            response = fetch()

        if response.status_code != 200:
            raise AudioAddictError(
                self._t(30111).format(code=response.status_code)
            )

        servers = []
        for raw_line in response.text.splitlines():
            line = raw_line.strip()
            if line.lower().startswith("file") and "=" in line:
                candidate = line.split("=", 1)[1].strip()
                if self._is_public_stream_url(candidate):
                    servers.append(candidate)
                else:
                    self._log("Rejected unsafe or unresolvable playlist URL")

        if not servers:
            raise AudioAddictError(self._t(30112))

        return servers

    def resolve_stream(self, channel_key, require_probe=False):
        """Return a playable linear stream URL, with bounded probing.

        With ``require_probe`` only a server that answered a probe with 2xx
        is returned; anything less raises. The background service uses this
        when it reconnects, so that Kodi is not asked to open a stream while
        the connection or the service is down.
        """
        servers = self._playlist_servers(channel_key)

        # Fast path: if the previous playback on this network was seen
        # running by the background service, reuse that stream host without
        # probing. The confirmation is consumed here, so a start that never
        # gets confirmed (the server failed) is followed by a probed start.
        trusted_host = take_confirmed_stream_host(self.network)
        if trusted_host and not require_probe:
            for server in servers:
                if urlsplit(server).netloc.lower() == trusted_host:
                    self._log(
                        "Using the previously confirmed stream host without "
                        f"probing: {self._safe_url_for_log(server)}"
                    )
                    return server, len(servers)

        # Keep startup responsive: probe at most the first two playlist
        # candidates with short streamed GET requests. A network error or
        # timeout is inconclusive, so Kodi is still allowed to try that URL.
        # An explicit HTTP rejection is treated as a negative result.
        probe_limit = min(len(servers), 2)
        inconclusive = []

        for server in servers[:probe_limit]:
            response = None
            safe_server = self._safe_url_for_log(server)

            try:
                response, resolved_server = self._probe_stream_with_redirects(server)

                if 200 <= response.status_code < 300:
                    return resolved_server, len(servers)

                self._log(
                    f"Stream probe rejected {safe_server} "
                    f"(HTTP {response.status_code})"
                )

            except ValueError as exc:
                self._log(f"Rejected unsafe stream redirect: {exc}", xbmc.LOGDEBUG)

            except requests.RequestException as exc:
                inconclusive.append(server)
                self._log(
                    f"Stream probe inconclusive for {safe_server}: "
                    f"{type(exc).__name__}"
                )

            finally:
                if response is not None:
                    response.close()

        if require_probe:
            self._log("No streaming server answered the probe")
            raise AudioAddictError(self._t(30110))

        # A timeout/connection failure does not prove Kodi cannot play the
        # stream. Let Kodi try the first inconclusive candidate.
        if inconclusive:
            fallback = inconclusive[0]
            self._log(
                "Using an inconclusive stream candidate after bounded probing: "
                f"{self._safe_url_for_log(fallback)}",
                xbmc.LOGDEBUG,
            )
            return fallback, len(servers)

        # If the probed candidates were explicitly rejected but further
        # playlist servers exist, avoid probing the whole list serially and
        # let Kodi try the next unprobed candidate directly.
        if len(servers) > probe_limit:
            fallback = servers[probe_limit]
            self._log(
                "Using an unprobed stream candidate after bounded probing: "
                f"{self._safe_url_for_log(fallback)}",
                xbmc.LOGDEBUG,
            )
            return fallback, len(servers)

        self._log(
            "All probed streaming servers were explicitly rejected",
            xbmc.LOGDEBUG,
        )
        raise AudioAddictError(self._t(30110))
