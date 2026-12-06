"""Image ingest (decode check, EXIF, normalise) and WAV levelling. macOS tools: exiftool, sips."""
from __future__ import annotations

import array
import json
import math
import os
import subprocess
import sys
import wave
from pathlib import Path

EXIF_TAGS = (
    "ExposureTime", "FNumber", "ISO", "LightValue", "FocalLength", "FocalLengthIn35mmFormat",
    "DateTimeOriginal", "OffsetTimeOriginal", "Flash", "Orientation", "Make", "Model",
    "GPSLatitude", "GPSLongitude",
    "FileTypeExtension",  # from the file's content, not its name: "jpg", "heic", "png", "dng", ...
)
# EXIF Orientation -> sips args that make the image upright. -r is clockwise. sips flips before it
# rotates whatever the argument order (checked on a synthetic image), so 5 (transpose) is
# flip-then-rotate-270 and 7 (transverse) is flip-then-rotate-90.
SIPS_ORIENT = {
    2: ["-f", "horizontal"],
    3: ["-r", "180"],
    4: ["-f", "vertical"],
    5: ["-r", "270", "-f", "horizontal"],
    6: ["-r", "90"],
    7: ["-r", "90", "-f", "horizontal"],
    8: ["-r", "270"],
}


def decodable(path: Path) -> bool:
    """True if macOS can decode the file as an image (any format sips reads: JPEG, HEIC, PNG, TIFF,
    WebP, AVIF, camera RAW/DNG, ...). sips reads the pixel size from the content, whatever the name;
    junk and truncated files have no size, and PDFs report 0 x 0."""
    try:
        out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(path)],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    size = {}
    for line in out.splitlines():
        key, _, value = line.strip().partition(": ")
        if key in ("pixelWidth", "pixelHeight"):
            try:
                size[key] = float(value)
            except ValueError:
                return False
    return size.get("pixelWidth", 0) > 0 and size.get("pixelHeight", 0) > 0


def file_ext(exif: dict) -> str:
    """Extension for the stored original, from exiftool's content-based file type."""
    ext = str(exif.get("FileTypeExtension") or "").lower()
    return ext if ext.isalnum() and len(ext) <= 5 else "img"


def read_exif(path: Path) -> dict:
    out = subprocess.run(
        ["exiftool", "-j", "-n", *[f"-{t}" for t in EXIF_TAGS], str(path)],
        capture_output=True, text=True, timeout=20, check=True,
    ).stdout
    data = json.loads(out)[0]
    data.pop("SourceFile", None)
    return data


def redact_gps(exif: dict) -> dict:
    """Copy safe to persist: GPS rounded to 1 dp (~10 km)."""
    safe = {k: v for k, v in exif.items() if not k.startswith("GPS")}
    lat, lon = exif.get("GPSLatitude"), exif.get("GPSLongitude")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        safe["approx_lat"], safe["approx_lon"] = round(lat, 1), round(lon, 1)
    return safe


def normalise(src: Path, dst: Path, orientation: int | None, long_edge: int = 1568) -> None:
    """Upright JPEG with no metadata (no Orientation tag, no GPS); keeps the ICC profile.

    Built in a hidden temp file next to dst and moved into place only once stripped, so dst
    never exists with the original metadata (the server serves dst as soon as it exists).
    """
    tmp = dst.with_name(f".{dst.stem}.tmp.jpg")
    cmd = ["sips", "-s", "format", "jpeg", "-s", "formatOptions", "85", "-Z", str(long_edge)]
    cmd += SIPS_ORIENT.get(orientation if isinstance(orientation, int) else 1, [])
    try:
        subprocess.run([*cmd, str(src), "--out", str(tmp)], capture_output=True, timeout=30, check=True)
        subprocess.run(
            ["exiftool", "-q", "-q", "-overwrite_original", "-all=", "-tagsfromfile", "@", "-icc_profile", str(tmp)],
            capture_output=True, timeout=20, check=True,
        )
        if any(k.startswith("GPS") for k in read_exif(tmp)):
            raise RuntimeError("GPS tags survived the metadata strip")
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def level(src: Path, dst: Path, rms_db: float = -18.0, peak_db: float = -1.0, fade_s: float = 0.15) -> dict:
    """Gain toward target RMS without exceeding the peak ceiling, then a linear fade-out. 16-bit PCM only."""
    with wave.open(str(src), "rb") as w:
        params = w.getparams()
        if params.sampwidth != 2:
            raise ValueError(f"expected 16-bit PCM, got {params.sampwidth * 8}-bit")
        samples = array.array("h", w.readframes(params.nframes))
    if sys.byteorder == "big":
        samples.byteswap()

    n = len(samples)
    peak = max((abs(s) for s in samples), default=0) / 32768
    rms = math.sqrt(sum(s * s for s in samples) / n) / 32768 if n else 0.0
    if peak > 0 and rms > 0:
        gain = min(10 ** (rms_db / 20) / rms, 10 ** (peak_db / 20) / peak)
    else:
        gain = 1.0

    ch = params.nchannels
    frames = n // ch
    fade_frames = min(frames, int(fade_s * params.framerate))
    fade_start = frames - fade_frames
    out = array.array("h", bytes(2 * n))
    for i in range(n):
        g = gain
        f = i // ch
        if f >= fade_start and fade_frames:
            g *= (frames - 1 - f) / fade_frames
        v = int(round(samples[i] * g))
        out[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
    if sys.byteorder == "big":
        out.byteswap()
    with wave.open(str(dst), "wb") as w:
        w.setparams(params)
        w.writeframes(out.tobytes())
    return {"gain_db": round(20 * math.log10(gain), 2), "in_rms_db": _db(rms), "out_rms_db": _db(rms * gain), "out_peak_db": _db(peak * gain)}


def _db(x: float) -> float | None:
    return round(20 * math.log10(x), 2) if x > 0 else None
