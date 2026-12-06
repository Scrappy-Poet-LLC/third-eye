"""Regenerates the simulated camera's JPEGs (synthetic pictures, no real photos).

    python3 tests/fixtures/camera/make.py

preview-0..7.jpg: 320x240 frames with a bar that moves, so a live stream visibly changes.
photo.jpg: 1600x1200, a simple sunset scene (sky gradient, sun, sea, a pier), for captures.
Writes 24-bit BMPs with the stdlib, converts them with sips (macOS) and strips metadata with exiftool.
"""
import math
import struct
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def bmp(width: int, height: int, pixel) -> bytes:
    row_pad = (4 - (width * 3) % 4) % 4
    rows = []
    for y in range(height - 1, -1, -1):  # bottom-up
        row = bytearray()
        for x in range(width):
            r, g, b = pixel(x, y)
            row += bytes((b, g, r))
        rows.append(bytes(row) + b"\x00" * row_pad)
    data = b"".join(rows)
    header = struct.pack("<2sIHHI", b"BM", 54 + len(data), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(data), 2835, 2835, 0, 0)
    return header + info + data


def to_jpeg(bmp_bytes: bytes, out: Path, quality: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.bmp"
        src.write_bytes(bmp_bytes)
        subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", str(quality), str(src),
                        "--out", str(out)], check=True, capture_output=True)
    # Like the board's JPEGs: no EXIF or other metadata.
    subprocess.run(["exiftool", "-q", "-q", "-overwrite_original", "-all=", str(out)], check=True, capture_output=True)


def scene(width: int, height: int, bar: float | None = None):
    horizon = int(height * 0.62)
    sun_x, sun_y, sun_r = width * 0.66, height * 0.5, height * 0.09
    pier_y = int(height * 0.7)

    def pixel(x, y):
        if y < horizon:
            t = y / horizon
            r, g, b = int(40 + 215 * t), int(30 + 120 * t), int(90 - 30 * t)
            if math.hypot(x - sun_x, y - sun_y) < sun_r:
                r, g, b = 255, 215, 120
        else:
            t = (y - horizon) / (height - horizon)
            shimmer = 40 if abs(x - sun_x) < sun_r * (1.2 - t) and (y // max(1, height // 120)) % 2 else 0
            r, g, b = int(60 - 40 * t) + shimmer, int(50 - 30 * t) + shimmer, int(90 - 40 * t) + shimmer // 2
            if pier_y <= y < pier_y + height // 60 and x < width * 0.45:
                r, g, b = 25, 20, 20
            if y >= pier_y and x < width * 0.45 and (x // max(1, width // 16)) % 2 == 0 and x % max(1, width // 16) < width // 160 + 1:
                r, g, b = 25, 20, 20
        if bar is not None and abs(x - bar) < width * 0.02:
            r, g, b = 240, 240, 240
        return max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b))
    return pixel


def main() -> None:
    for i in range(8):
        to_jpeg(bmp(320, 240, scene(320, 240, bar=20 + i * 40)), HERE / f"preview-{i}.jpg", 60)
    to_jpeg(bmp(1600, 1200, scene(1600, 1200)), HERE / "photo.jpg", 80)


if __name__ == "__main__":
    main()
