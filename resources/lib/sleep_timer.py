# -*- coding: utf-8 -*-
"""Sleep timer: stops the add-on's playback after a time the user picks.

The timer is two properties on Kodi's home window, so the plugin (which sets
it from the dialog) and the background service (which stops the playback)
see the same value without any file, and it is gone when Kodi exits.
"""
from __future__ import annotations

import re
import threading
import time

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

ADDON_ID = "plugin.audio.difm"
HOME_WINDOW = 10000
PROP_UNTIL = f"{ADDON_ID}.sleep_until"
PROP_MINUTES = f"{ADDON_ID}.sleep_minutes"

STEP_MINUTES = 5
MAX_MINUTES = 720

DIALOG_XML = "script-difm-sleeptimer.xml"
CAPTION, COUNTDOWN, MINUS, VALUE, PLUS, CLEAR, CLOSE = 107, 101, 102, 103, 104, 105, 106
SHOW_IN_FULLSCREEN = 108
SETTING_FULLSCREEN = "sleep_countdown_fullscreen"
ACTION_PREVIOUS_MENU = 10

# Fullscreen music window, and where the countdown goes in it: top left, one
# line below the skin's header. Given for a 1920x1080 skin and scaled to the
# coordinate system of the skin in use.
VISUALISATION_WINDOW = 12006
OVERLAY_BOX = (45, 46, 400, 38)
OVERLAY_COLOR = "FFFFFFFF"
# Small fonts most skins define, tried in this order if the skin has no
# monospaced one.
SMALL_FONTS = ("font10", "font12", "font13")
ACTION_NAV_BACK = 92


def _home():
    return xbmcgui.Window(HOME_WINDOW)


def _number(prop):
    try:
        return float(_home().getProperty(prop))
    except (TypeError, ValueError):
        return 0.0


def start(minutes):
    """Start (or restart) the timer; it runs out ``minutes`` from now."""
    home = _home()
    home.setProperty(PROP_UNTIL, repr(time.time() + minutes * 60))
    home.setProperty(PROP_MINUTES, str(int(minutes)))


def clear():
    home = _home()
    home.clearProperty(PROP_UNTIL)
    home.clearProperty(PROP_MINUTES)


def remaining(now=None):
    """Seconds left on the timer (0 once it has run out), None if none is set."""
    until = _number(PROP_UNTIL)
    if until <= 0:
        return None
    return max(0, until - (time.time() if now is None else now))


def minutes_set():
    """The duration the running timer was started with, 0 if none is set."""
    return int(_number(PROP_MINUTES)) if remaining() else 0


def due(now=None):
    return remaining(now) == 0


def format_countdown(seconds):
    seconds = int(seconds + 0.999)
    return "%02d:%02d:%02d" % (seconds // 3600, seconds % 3600 // 60, seconds % 60)


def countdown_in_fullscreen():
    """Whether the user wants the countdown in the fullscreen music view."""
    return xbmcaddon.Addon(ADDON_ID).getSetting(SETTING_FULLSCREEN) != "false"


def format_hhmm(seconds):
    """Countdown in whole minutes, rounded up so the last minute reads 00:01."""
    minutes = int((seconds + 59.999) // 60)
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def _read(path):
    handle = xbmcvfs.File(path)
    try:
        return handle.read()
    finally:
        handle.close()


def _skin_layout():
    """Size of the skin's coordinate system and the font for the countdown.

    A label added to a skin window can only use fonts the skin defines, so
    the skin's own files are read: a monospaced font if there is one (the
    smallest), otherwise a small standard one.
    """
    width, height, folder, font = 1920, 1080, "1080i", SMALL_FONTS[-1]
    try:
        resolutions = [
            dict(re.findall(r'(\w+)="([^"]*)"', tag))
            for tag in re.findall(r"<res\b[^>]*>", _read("special://skin/addon.xml"))
        ]
        chosen = next(
            (r for r in resolutions if r.get("default") == "true"),
            resolutions[0] if resolutions else None,
        )
        if chosen:
            width, height = int(chosen["width"]), int(chosen["height"])
            folder = chosen.get("folder", folder)
        names, mono = set(), []
        fonts = _read(f"special://skin/{folder}/Font.xml")
        for block in re.findall(r"<font>(.*?)</font>", fonts, re.S):
            name = re.search(r"<name>\s*(.*?)\s*</name>", block)
            if not name:
                continue
            names.add(name.group(1))
            filename = re.search(r"<filename>\s*(.*?)\s*</filename>", block)
            size = re.search(r"<size>\s*(\d+)", block)
            if "mono" in (name.group(1) + (filename.group(1) if filename else "")).lower():
                mono.append((int(size.group(1)) if size else 0, name.group(1)))
        if mono:
            font = min(mono)[1]
        else:
            font = next((f for f in SMALL_FONTS if f in names), font)
    except Exception as exc:
        xbmc.log(f"[{ADDON_ID}] skin layout not readable: {exc!r}", xbmc.LOGDEBUG)
    return width, height, font


class FullscreenCountdown:
    """Shows the running timer as HH:MM in Kodi's fullscreen music view.

    The background service adds a label to the skin's window and keeps it up
    to date. Kodi may throw the window's controls away whenever the window
    closes, so nothing here holds on to the label: every update looks it up
    again by its id and adds a new one if it is gone, and it is blanked, not
    removed, when the timer ends (and used again by the next timer).
    """

    def __init__(self):
        self.control_id = None
        self.text = None
        self._keep = None
        self._layout = None

    def _find(self, window):
        if self.control_id is None:
            return None
        try:
            control = window.getControl(self.control_id)
        except Exception:
            return None
        return control if isinstance(control, xbmcgui.ControlLabel) else None

    def _add(self, window, text):
        skin = xbmc.getSkinDir()
        if self._layout is None or self._layout[0] != skin:
            self._layout = (skin, _skin_layout())
        width, height, font = self._layout[1]
        left, top, box_width, box_height = OVERLAY_BOX
        label = xbmcgui.ControlLabel(
            left * width // 1920,
            top * height // 1080,
            box_width * width // 1920,
            box_height * height // 1080,
            text,
            font=font,
            textColor=OVERLAY_COLOR,
        )
        window.addControl(label)
        self.control_id = label.getId()
        self._keep = (window, label)
        xbmc.log(
            f"[{ADDON_ID}] Sleep timer countdown added to the fullscreen view "
            f"(font {font})",
            xbmc.LOGDEBUG,
        )

    def _blank(self):
        """Nothing of ours shows: no label yet, or it is already empty."""
        return self.control_id is None or self.text == ""

    def update(self, now=None, off=False):
        left = None if off else remaining(now)
        text = format_hhmm(left) if left else ""
        if not text and self._blank():
            return
        if not xbmc.getCondVisibility("Window.IsActive(visualisation)"):
            return
        # Read on every update, so the switch in the dialog applies at once.
        if text and not countdown_in_fullscreen():
            text = ""
            if self._blank():
                return
        window = xbmcgui.Window(VISUALISATION_WINDOW)
        label = self._find(window)
        if label is None:
            self.control_id = None
            if text:
                self._add(window, text)
        elif text != self.text:
            label.setLabel(text)
        self.text = text


class SleepTimerDialog(xbmcgui.WindowXMLDialog):
    """Countdown, a stepper in 5-minute steps, a button to clear the timer and
    the switch for the countdown in the fullscreen view.

    Every step sets the timer at once to the duration shown.
    """

    def onInit(self):
        self._t = xbmcaddon.Addon(ADDON_ID).getLocalizedString
        self._open = True
        self._refresh()
        self._show_switch(countdown_in_fullscreen())
        self.setFocusId(PLUS)
        threading.Thread(target=self._tick, daemon=True).start()

    def _tick(self):
        monitor = xbmc.Monitor()
        while self._open and not monitor.waitForAbort(0.5):
            self._refresh()
        if self._open:
            self.close()

    def _refresh(self):
        try:
            left = remaining()
            running = bool(left)
            self.getControl(CAPTION).setLabel(self._t(30065) if running else "")
            self.getControl(COUNTDOWN).setLabel(
                format_countdown(left) if running else self._t(30062)
            )
            self.getControl(VALUE).setLabel(
                self._t(30063).format(minutes=minutes_set())
            )
        except Exception as exc:
            xbmc.log(f"[{ADDON_ID}] sleep timer dialog: {exc!r}", xbmc.LOGDEBUG)

    def _show_switch(self, on):
        self.getControl(SHOW_IN_FULLSCREEN).setLabel(
            self._t(30066), label2=self._t(30067 if on else 30068)
        )

    def _toggle_fullscreen(self):
        on = not countdown_in_fullscreen()
        xbmcaddon.Addon(ADDON_ID).setSetting(SETTING_FULLSCREEN, "true" if on else "false")
        self._show_switch(on)

    def _step(self, delta):
        minutes = max(0, min(MAX_MINUTES, minutes_set() + delta))
        if minutes:
            start(minutes)
        else:
            clear()
        self._refresh()

    def onClick(self, control_id):
        if control_id == PLUS:
            self._step(STEP_MINUTES)
        elif control_id == MINUS:
            self._step(-STEP_MINUTES)
        elif control_id == CLEAR:
            clear()
            self._refresh()
        elif control_id == SHOW_IN_FULLSCREEN:
            self._toggle_fullscreen()
        elif control_id == CLOSE:
            self.close()

    def onAction(self, action):
        if action.getId() in (ACTION_PREVIOUS_MENU, ACTION_NAV_BACK):
            self.close()

    def close(self):
        self._open = False
        super().close()


def show_dialog():
    path = xbmcaddon.Addon(ADDON_ID).getAddonInfo("path")
    dialog = SleepTimerDialog(DIALOG_XML, path, "Default", "1080i")
    dialog.doModal()
    del dialog
