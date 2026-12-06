"""Fixed rules: camera EXIF settings -> sound descriptors, per mode.

Pure functions, no I/O. Input is a dict of exiftool `-j -n` values.
Bands are half-open: each list holds (upper_bound_exclusive, phrase), and the
last entry's bound is infinity.
"""
from __future__ import annotations

import math

INF = math.inf
REQUIRED = ("ExposureTime", "FNumber", "ISO")
MODES = ("capture", "score", "express")


class MissingCameraSettings(ValueError):
    pass


def _band(value: float, bands: list[tuple[float, str]]) -> str:
    for upper, phrase in bands:
        if value < upper:
            return phrase
    raise AssertionError("bands must end with INF")


TRANSIENTS = [  # keyed by BPM
    (72, "soft, unhurried, smeared attacks with long decays"),
    (88, "relaxed, rounded attacks"),
    (104, "steady, natural attacks"),
    (120, "brisk, crisp transients"),
    (INF, "tight, staccato, rapid-fire transients"),
]
GRAIN = [  # keyed by ISO
    (100, "pristine, ultra-clean hi-fi recording"),
    (400, "clean recording with a faint air of room noise"),
    (1600, "subtle tape hiss and warm analog grain"),
    (INF, "gritty analog saturation and crackle"),
]
LIGHT = [  # keyed by light value (LV); phrased as ambience, i.e. how the light sounds
    (3, "near-silent, hushed ambience with a dark low end"),
    (5, "subdued, low-lit hush with a softened high end"),
    (7, "close, warm, intimate ambience"),
    (10, "even, diffuse ambience"),
    (13, "open, airy ambience"),
    (INF, "bright, buzzing open air with a crisp high end"),
]
MOOD = [  # keyed by LV
    (3, "hushed, nocturnal, dark low end"),
    (5, "subdued, wistful, soft high end"),
    (7, "warm, intimate"),
    (10, "open, easy-going"),
    (13, "bright, lively"),
    (INF, "vivid, sparkling high end"),
]
DEPTH = [  # keyed by 35mm-equivalent f-number
    (4, "dry, close-mic'd foreground with a veiled, distant background"),
    (11, "balanced foreground and background"),
    (INF, "deep focus, with distant sounds crisp and detailed"),
]
WIDTH = [  # keyed by 35mm-equivalent focal length
    (20, "very wide, enveloping stereo field"),
    (35, "wide, open stereo field"),
    (70, "natural stereo image"),
    (INF, "narrow, focused, centred stereo image"),
]
TIME_OF_DAY = [  # keyed by local hour
    (5, "night"),
    (8, "dawn"),
    (12, "morning"),
    (17, "afternoon"),
    (20, "evening"),
    (INF, "night"),
]
FLASH_PHRASE = "a sudden, flat, harsh accent"


def _num(exif: dict, key: str) -> float | None:
    v = exif.get(key)
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(v) and v > 0:
        return float(v)
    return None


def require_settings(exif: dict) -> None:
    missing = [k for k in REQUIRED if _num(exif, k) is None]
    if missing:
        raise MissingCameraSettings(
            "This photo has no camera settings (missing "
            + ", ".join(missing)
            + "). Use a photo taken with a camera."
        )


def bpm_from_shutter(t: float) -> int:
    bpm = round(68 + 11.27 * (math.log2(1 / t) - 5.04))
    return max(60, min(140, bpm))


def light_value(exif: dict) -> float:
    lv = exif.get("LightValue")
    if isinstance(lv, (int, float)) and math.isfinite(lv):
        return float(lv)
    n, t, iso = exif["FNumber"], exif["ExposureTime"], exif["ISO"]
    return math.log2(n * n / t) - math.log2(iso / 100)


def equivalent_aperture(exif: dict) -> float:
    n = exif["FNumber"]
    fl, fl35 = _num(exif, "FocalLength"), _num(exif, "FocalLengthIn35mmFormat")
    return n * fl35 / fl if fl and fl35 else n


def local_hour(exif: dict) -> int | None:
    dt = exif.get("DateTimeOriginal")
    if not isinstance(dt, str):
        return None
    try:  # "YYYY:MM:DD HH:MM:SS" -- already local time on cameras
        hour = int(dt.split(" ")[1].split(":")[0])
    except (IndexError, ValueError):
        return None
    return hour if 0 <= hour <= 23 else None


def flash_fired(exif: dict) -> bool:
    v = exif.get("Flash")
    return isinstance(v, int) and not isinstance(v, bool) and (v & 1) == 1


def approx_location(exif: dict) -> str | None:
    lat, lon = exif.get("GPSLatitude"), exif.get("GPSLongitude")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        return f"{lat:.1f}, {lon:.1f}"
    return None


def describe(exif: dict) -> dict:
    """Returns {bpm, capture: [...], score: [...], express: [...], context: {...}, settings: {...}}."""
    require_settings(exif)
    t = exif["ExposureTime"]
    bpm = bpm_from_shutter(t)
    lv = light_value(exif)
    n_eq = equivalent_aperture(exif)
    fl35 = _num(exif, "FocalLengthIn35mmFormat")
    hour = local_hour(exif)

    transients = _band(bpm, TRANSIENTS)
    grain = _band(exif["ISO"], GRAIN)
    light = _band(lv, LIGHT)
    mood = _band(lv, MOOD)
    depth = _band(n_eq, DEPTH)
    width = _band(fl35, WIDTH) if fl35 else None
    tod = _band(hour, TIME_OF_DAY) if hour is not None else None
    flash = FLASH_PHRASE if flash_fired(exif) else None

    def keep(*xs):
        return [x for x in xs if x]

    return {
        "bpm": bpm,
        "capture": keep(transients, grain, light, depth, width, tod),
        "score": keep(transients, grain, light, mood, tod),
        "express": keep(transients, grain, light, mood, depth, width, flash),
        "context": {k: v for k, v in {"approx_location": approx_location(exif)}.items() if v},
        "settings": {
            "shutter_s": t,
            "f_number": exif["FNumber"],
            "iso": exif["ISO"],
            "light_value": round(lv, 2),
            "equivalent_f_number": round(n_eq, 2),
            "focal_35mm": fl35,
            "hour": hour,
            "flash_fired": flash_fired(exif),
        },
    }
