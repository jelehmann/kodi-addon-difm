# -*- coding: utf-8 -*-
"""Fullscreen background artwork built from square track covers.

Skins scale whatever is in the "fanart" slot to fill the screen, and an
add-on cannot change that. To present a square cover untouched in the centre
of a wide screen, a screen-sized image is composed locally: the cover in the
middle, and on both sides an abstract colour gradient derived from the cover
itself (five vertical zones per side, analysed and interpolated in OKLab).

The composition has no Kodi dependency beyond logging and paths, so
``compose_background()`` can be exercised outside Kodi.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import tempfile
from pathlib import Path

import requests
import xbmc
import xbmcaddon
import xbmcvfs

from resources.lib.client import AudioAddictClient

ADDON_ID = "plugin.audio.difm"

# --- Central configuration ------------------------------------------------
# Starting values; tune them visually against different cover motifs.
CONFIG = {
    "zones": 5,                 # vertical colour zones per side
    "edge_width": 0.15,         # share of the cover width analysed per side
    "analysis_size": 128,       # the cover is downsampled to this for analysis
    "brightness": 0.85,         # background lightness relative to the cover
    "saturation": 0.85,         # background chroma relative to the cover
    "outer_darkening": 0.15,    # extra reduction towards the screen edge
    "dither": True,             # fine noise against colour banding
    "dither_sigma": 1.6,        # noise strength in 8-bit levels
    "max_lightness": 0.74,      # keeps bright covers from glaring (OKLab L)
    "global_blend": 0.2,        # pull zone colours towards the cover palette
    "jpeg_quality": 92,
}

DEFAULT_CANVAS = (1920, 1080)
MAX_CANVAS = (3840, 2160)
MIN_CANVAS = (1280, 720)
MAX_COVER_BYTES = 8 * 1024 * 1024
# Limits checked from the image header, before any pixel data is decoded.
MAX_COVER_PIXELS = 20 * 1000 * 1000
ALLOWED_COVER_FORMATS = ("JPEG", "PNG", "WEBP")
KEEP_FILES = 3

# Neutral dark gradient used when a cover cannot be analysed (OKLab).
FALLBACK_STOPS = [
    (0.20, 0.0, -0.004),
    (0.18, 0.0, -0.004),
    (0.16, 0.0, -0.003),
    (0.14, 0.0, -0.003),
    (0.12, 0.0, -0.002),
]

# Resolution of the small gradient that Pillow then scales up to bar size.
_GRADIENT_ROWS = 256
_GRADIENT_COLUMNS = 32


def _log(message):
    xbmc.log(f"[{ADDON_ID}] {message}", xbmc.LOGDEBUG)


# --- Colour space helpers (sRGB <-> OKLab) --------------------------------

def _srgb_to_linear(value):
    value /= 255.0
    if value <= 0.04045:
        return value / 12.92
    return ((value + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(value):
    value = min(1.0, max(0.0, value))
    if value <= 0.0031308:
        value *= 12.92
    else:
        value = 1.055 * (value ** (1 / 2.4)) - 0.055
    return int(round(value * 255))


def _cbrt(value):
    return math.copysign(abs(value) ** (1 / 3), value)


def rgb_to_oklab(rgb):
    r, g, b = (_srgb_to_linear(channel) for channel in rgb)
    l = _cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    m = _cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    s = _cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    return (
        0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s,
        1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s,
    )


def oklab_to_rgb(lab):
    lightness, a, b = lab
    l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (
        _linear_to_srgb(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
        _linear_to_srgb(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
        _linear_to_srgb(-0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s),
    )


def _mix(first, second, amount):
    return tuple(a + (b - a) * amount for a, b in zip(first, second))


def _distance(first, second):
    return sum((a - b) ** 2 for a, b in zip(first, second))


def _chroma(lab):
    return math.hypot(lab[1], lab[2])


# --- Colour analysis ------------------------------------------------------

def _clusters(points, count, iterations=8):
    """Small deterministic k-means in OKLab; returns (centre, share) pairs."""
    if not points:
        return []
    ordered = sorted(points)
    count = max(1, min(count, len(ordered)))
    centres = [
        ordered[int((index + 0.5) * len(ordered) / count)]
        for index in range(count)
    ]

    groups = []
    for _ in range(iterations):
        groups = [[] for _ in centres]
        for point in points:
            nearest = min(
                range(len(centres)),
                key=lambda index: _distance(point, centres[index]),
            )
            groups[nearest].append(point)
        updated = []
        for centre, group in zip(centres, groups):
            if group:
                size = len(group)
                centre = tuple(sum(p[i] for p in group) / size for i in range(3))
            updated.append(centre)
        if updated == centres:
            break
        centres = updated

    total = float(len(points))
    return [
        (centre, len(group) / total)
        for centre, group in zip(centres, groups)
        if group
    ]


def _representative(points):
    """Pick the colour that characterises a zone.

    Frequent colours win; chroma adds a little weight so that a defining
    colour beats an equally common grey. Small clusters (lettering, logos,
    stray highlights) are not eligible.
    """
    clusters = _clusters(points, 3)
    if not clusters:
        return None
    eligible = [item for item in clusters if item[1] >= 0.2] or clusters
    return max(
        eligible,
        key=lambda item: item[1] * (1.0 + 1.5 * _chroma(item[0])),
    )[0]


def analyse_cover(cover, config=CONFIG):
    """Return ``(left_stops, right_stops)`` as OKLab colours, top to bottom."""
    from PIL import Image

    size = int(config["analysis_size"])
    zones = int(config["zones"])
    resample = getattr(Image, "Resampling", Image).BILINEAR
    small = cover.convert("RGB").resize((size, size), resample)
    pixels = list(small.getdata())
    lab = [rgb_to_oklab(pixel) for pixel in pixels]

    # Global palette from a sparse sample of the whole cover.
    sample = [
        lab[y * size + x]
        for y in range(0, size, 4)
        for x in range(0, size, 4)
    ]
    palette = [
        centre for centre, share in _clusters(sample, 5, iterations=10)
        if share >= 0.1
    ]

    edge = max(1, int(round(size * float(config["edge_width"]))))
    sides = []
    for columns in (range(0, edge), range(size - edge, size)):
        stops = []
        for zone in range(zones):
            top = zone * size // zones
            bottom = (zone + 1) * size // zones
            points = [
                lab[y * size + x]
                for y in range(top, bottom)
                for x in columns
            ]
            colour = _representative(points)
            if colour is None:
                colour = FALLBACK_STOPS[min(zone, len(FALLBACK_STOPS) - 1)]
            if palette:
                nearest = min(palette, key=lambda item: _distance(item, colour))
                colour = _mix(colour, nearest, float(config["global_blend"]))
            stops.append(colour)
        sides.append(stops)
    return sides[0], sides[1]


def _refine(colour, config):
    """Tone a cover colour down so the cover stays the visual centre."""
    lightness, a, b = colour
    lightness = min(
        lightness * float(config["brightness"]),
        float(config["max_lightness"]),
    )
    saturation = float(config["saturation"])
    return (max(0.0, lightness), a * saturation, b * saturation)


# --- Gradient rendering ---------------------------------------------------

def _vertical_profile(stops, rows):
    """Interpolate stops (placed at zone centres) into a smooth column."""
    count = len(stops)
    positions = [(index + 0.5) / count for index in range(count)]
    profile = []
    for row in range(rows):
        at = (row + 0.5) / rows
        if at <= positions[0]:
            profile.append(stops[0])
        elif at >= positions[-1]:
            profile.append(stops[-1])
        else:
            upper = next(i for i in range(1, count) if positions[i] >= at)
            span = positions[upper] - positions[upper - 1]
            profile.append(
                _mix(stops[upper - 1], stops[upper], (at - positions[upper - 1]) / span)
            )

    # Two box-blur passes remove the kinks at the stops, which would
    # otherwise show up as faint horizontal bands.
    radius = max(1, rows // 20)
    for _ in range(2):
        smoothed = []
        for row in range(rows):
            window = profile[max(0, row - radius):row + radius + 1]
            smoothed.append(
                tuple(sum(p[i] for p in window) / len(window) for i in range(3))
            )
        profile = smoothed
    return profile


def _side_gradient(stops, size, inner_on_right, config=CONFIG):
    """Render one side bar: vertical colour profile, darker towards the edge."""
    from PIL import Image

    width, height = size
    profile = _vertical_profile(
        [_refine(stop, config) for stop in stops], _GRADIENT_ROWS
    )
    darkening = float(config["outer_darkening"])

    data = []
    for lightness, a, b in profile:
        for column in range(_GRADIENT_COLUMNS):
            # 0 next to the cover, 1 at the outer screen edge.
            outward = column / (_GRADIENT_COLUMNS - 1)
            if inner_on_right:
                outward = 1.0 - outward
            eased = outward * outward * (3.0 - 2.0 * outward)
            factor = 1.0 - darkening * eased
            data.append(oklab_to_rgb((lightness * factor, a * factor, b * factor)))

    small = Image.new("RGB", (_GRADIENT_COLUMNS, _GRADIENT_ROWS))
    small.putdata(data)
    resample = getattr(Image, "Resampling", Image).BICUBIC
    bar = small.resize((width, height), resample)

    if config.get("dither"):
        try:
            from PIL import ImageChops

            noise = Image.effect_noise((width, height), float(config["dither_sigma"]))
            bar = ImageChops.add(
                bar, Image.merge("RGB", (noise, noise, noise)), 1, -128
            )
        except Exception as exc:  # Dithering is cosmetic; never fail on it.
            _log(f"dithering skipped: {exc!r}")
    return bar


def _sniff_format(data):
    """Return the image format named by the file signature, or None."""
    if data[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    return None


def _open_cover(data):
    """Open a cover with only the decoder its signature calls for.

    The signature is checked first, so data in any other format never
    reaches a Pillow plugin at all. Where Pillow supports it (8.0+), the
    allowlist is also enforced inside ``Image.open``.
    """
    from PIL import Image

    sniffed = _sniff_format(data)
    if sniffed not in ALLOWED_COVER_FORMATS:
        raise ValueError("Unsupported cover image format")
    try:
        return Image.open(io.BytesIO(data), formats=[sniffed])
    except TypeError:
        # Older Pillow without the ``formats`` argument.
        return Image.open(io.BytesIO(data))


def compose_background(data, canvas_size=DEFAULT_CANVAS, config=CONFIG):
    """Return JPEG bytes: the cover centred, gradients filling both sides.

    The cover is scaled to the full canvas height, keeping its aspect ratio,
    and pasted unchanged. If the colour analysis fails, a neutral dark
    gradient is used instead.
    """
    from PIL import Image

    canvas_width, canvas_height = canvas_size
    # Image.open() only reads the header. Reject unexpected formats and
    # oversized images before convert() decodes the pixel data, so a small
    # download cannot expand into a huge bitmap or reach rarely used decoders.
    source = _open_cover(data)
    if source.format not in ALLOWED_COVER_FORMATS:
        raise ValueError("Unsupported cover image format")
    width, height = source.size
    if width <= 0 or height <= 0:
        raise ValueError("Cover has no pixels")
    if width * height > MAX_COVER_PIXELS:
        raise ValueError("Cover has too many pixels")
    cover = source.convert("RGB")

    try:
        left_stops, right_stops = analyse_cover(cover, config)
    except Exception as exc:
        _log(f"cover analysis failed, using neutral gradient: {exc!r}")
        left_stops = right_stops = FALLBACK_STOPS

    scale = min(canvas_width / width, canvas_height / height)
    new_size = (
        max(1, int(round(width * scale))),
        max(1, int(round(height * scale))),
    )
    resample = getattr(Image, "Resampling", Image).LANCZOS
    scaled = cover.resize(new_size, resample)

    left = (canvas_width - new_size[0]) // 2
    top = (canvas_height - new_size[1]) // 2
    right_width = canvas_width - left - new_size[0]

    canvas = Image.new("RGB", canvas_size, oklab_to_rgb(FALLBACK_STOPS[2]))
    if left > 0:
        canvas.paste(
            _side_gradient(left_stops, (left, canvas_height), True, config),
            (0, 0),
        )
    if right_width > 0:
        canvas.paste(
            _side_gradient(right_stops, (right_width, canvas_height), False, config),
            (left + new_size[0], 0),
        )
    canvas.paste(scaled, (left, top))

    out = io.BytesIO()
    canvas.save(out, format="JPEG", quality=int(config["jpeg_quality"]))
    return out.getvalue()


# --- Kodi integration -----------------------------------------------------

def _screen_size():
    """Return the GUI resolution, clamped to a sane range."""
    try:
        width = int(xbmc.getInfoLabel("System.ScreenWidth"))
        height = int(xbmc.getInfoLabel("System.ScreenHeight"))
    except (TypeError, ValueError, AttributeError):
        return DEFAULT_CANVAS
    if width < MIN_CANVAS[0] or height < MIN_CANVAS[1]:
        return DEFAULT_CANVAS
    scale = min(1.0, MAX_CANVAS[0] / width, MAX_CANVAS[1] / height)
    return (int(width * scale) // 2 * 2, int(height * scale) // 2 * 2)


def _cache_dir():
    """Return the folder for composed backgrounds inside the add-on profile."""
    addon = xbmcaddon.Addon(ADDON_ID)
    profile = xbmcvfs.translatePath(addon.getAddonInfo("profile"))
    path = Path(profile) / "cover_fanart"
    os.makedirs(path, exist_ok=True)
    return path


def _download(url):
    """Download a cover with a size cap; redirects are not followed."""
    if not url.lower().startswith("https://"):
        raise ValueError("Cover URL is not HTTPS")
    if not AudioAddictClient._is_public_stream_url(url):
        raise ValueError("Untrusted cover destination")

    response = requests.get(
        url, stream=True, timeout=(5, 10), allow_redirects=False
    )
    try:
        if response.status_code != 200:
            raise ValueError(f"Cover download failed (HTTP {response.status_code})")
        data = b""
        for chunk in response.iter_content(64 * 1024):
            data += chunk
            if len(data) > MAX_COVER_BYTES:
                raise ValueError("Cover is too large")
        return data
    finally:
        response.close()


def _prune(folder, keep):
    """Delete older composed backgrounds, keeping the newest few."""
    try:
        files = sorted(
            folder.glob("*.jpg"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for stale in files[KEEP_FILES:]:
            if stale != keep:
                stale.unlink()
    except OSError as exc:
        _log(f"unable to prune cover backgrounds: {exc!r}")


def cover_fanart(cover_url):
    """Return a local screen-sized background for a cover URL, or "".

    The result is cached per cover, screen size and configuration. The file
    name is derived from those, so each cover gets its own path; Kodi caches
    textures by path and would otherwise keep showing the previous track.
    """
    if not cover_url:
        return ""

    temp_path = None
    try:
        folder = _cache_dir()
        canvas = _screen_size()
        key = f"{cover_url}|{canvas}|{sorted(CONFIG.items())}"
        name = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        target = folder / f"{name}.jpg"

        if not target.exists():
            image = compose_background(_download(cover_url), canvas)
            fd, temp_name = tempfile.mkstemp(
                dir=folder, prefix=f".{name}.", suffix=".tmp"
            )
            temp_path = Path(temp_name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(image)
            os.replace(temp_path, target)
            temp_path = None
        else:
            os.utime(target, None)

        _prune(folder, target)
        return str(target)

    except ImportError:
        _log("Pillow is not available; using the plain cover as background")
    except Exception as exc:
        _log(f"unable to build cover background: {exc!r}")
    finally:
        if temp_path is not None and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass

    return ""
