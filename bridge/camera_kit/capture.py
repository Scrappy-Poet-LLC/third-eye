# --- third-eye note -------------------------------------------------------------
# Verbatim copy of capture.py from the partner's MusicCameraKit (driver kit for the
# Seeed XIAO ESP32S3 Sense + OV3660 running UsbCamera.ino), copied 2026-12-06.
# Do not edit below this block: bridge/camera.py imports add_exif, exposure_from_sensor,
# find_port, ESPRESSIF_USB_VENDOR_ID and MAX_IMAGE_BYTES from it. To update, re-copy the
# kit's file and keep this header.
# ----------------------------------------------------------------------------------
#!/usr/bin/env python3
"""Spacebar camera for the XIAO ESP32S3 Sense running UsbCamera.ino.

Press SPACE in this window to take a photo; it is saved as a JPEG in a folder,
with EXIF metadata (date, camera, location, exposure). Press Q to quit.

Setup:   pip install pyserial
Run:     python capture.py                         saves into ./photos
         python capture.py --folder ~/Pictures/cam
         python capture.py --port COM5             if the board is not found automatically
         python capture.py --no-location           for photos taken somewhere else
         python capture.py --location 48.8584,2.2945 --place "Eiffel Tower, Paris"
         python capture.py --tag-existing          add EXIF to photos already in the folder
"""

import argparse
import re
import struct
import sys
import time
from datetime import datetime
from pathlib import Path

# ---------- EXIF settings (edit to taste) ----------

CAMERA_MAKE = "Seeed Studio"
CAMERA_MODEL = "XIAO ESP32S3 Sense OV3660"
SOFTWARE = "Music Camera capture.py"

# Default location written into every photo. Use --no-location when you are elsewhere.
DEFAULT_PLACE = "pointblank music school, 23-28 Penn St, London N1 5DL"
DEFAULT_LOCATION = (51.5359239, -0.0850901)      # latitude, longitude

# Exposure estimates. Shutter speed and gain are read from the sensor for each
# photo. ISO is gain x BASE_ISO; the sensor's true base sensitivity is not
# published, so 100 is an assumption. The lens is fixed: f/2.0 is the usual
# figure for OV3660 modules, not a published spec for this exact one. Set
# LENS_F_NUMBER = None to leave aperture out.
BASE_ISO = 100
LENS_F_NUMBER = 2.0
ESTIMATE_NOTE = ("Exposure time and ISO estimated from sensor registers "
                 "(ISO assumes base 100); aperture is the nominal lens value.")

# ---------------------------------------------------

ESPRESSIF_USB_VENDOR_ID = 0x303A
MAX_IMAGE_BYTES = 5 * 1024 * 1024


# ---------- EXIF writing (no extra libraries needed) ----------

BYTE, ASCII, SHORT, LONG, RATIONAL, UNDEFINED = 1, 2, 3, 4, 5, 7


def _ascii(text):
    return (ASCII, text.encode("ascii", errors="replace") + b"\x00")


def _long(n):
    return (LONG, struct.pack("<I", n))


def _rational(numerator, denominator):
    return (RATIONAL, struct.pack("<II", numerator, denominator))


def exposure_from_sensor(info):
    """Turns the board's raw sensor readings into (seconds, iso). Either may be None."""
    seconds = iso = None
    exp16, vts, frame_us = info.get("exp16", -1), info.get("vts", -1), info.get("frame_us", 0)
    if exp16 > 0 and vts > 0 and 10_000 <= frame_us <= 2_000_000:
        # Exposure is counted in sensor lines; one frame is `vts` lines and lasts frame_us.
        t = (exp16 / 16) / vts * frame_us / 1_000_000
        if 0 < t <= frame_us / 1_000_000 * 1.1:
            seconds = t
    gain16 = info.get("gain16", -1)
    if gain16 >= 0:
        iso = int(round(BASE_ISO * max(gain16, 16) / 16 / 10) * 10)
    return seconds, iso


def describe_exposure(seconds, iso):
    parts = []
    if seconds:
        parts.append(f"1/{round(1 / seconds)} s" if seconds < 1 else f"{seconds:.1f} s")
    if iso:
        parts.append(f"ISO {iso}")
    if LENS_F_NUMBER:
        parts.append(f"f/{LENS_F_NUMBER:g}")
    return ", ".join(parts)


def _degrees(value):
    """Decimal degrees -> three EXIF rationals (degrees, minutes, seconds)."""
    value = abs(value)
    d = int(value)
    m = int((value - d) * 60)
    s = round((value - d - m / 60) * 3600 * 10000)
    return (RATIONAL, struct.pack("<6I", d, 1, m, 1, s, 10000))


def _ifd(tags, offset):
    """Packs {tag: (type, data)} as a TIFF directory that will sit at `offset`."""
    unit = {BYTE: 1, ASCII: 1, SHORT: 2, LONG: 4, RATIONAL: 8, UNDEFINED: 1}
    entries = b""
    extra = b""
    extra_at = offset + 2 + 12 * len(tags) + 4
    for tag in sorted(tags):
        kind, data = tags[tag]
        count = len(data) // unit[kind]
        if len(data) <= 4:
            field = data.ljust(4, b"\x00")
        else:
            field = struct.pack("<I", extra_at + len(extra))
            extra += data + (b"\x00" if len(data) % 2 else b"")
        entries += struct.pack("<HHI", tag, kind, count) + field
    return struct.pack("<H", len(tags)) + entries + b"\x00\x00\x00\x00" + extra


def jpeg_size(jpeg):
    """Returns (width, height) read from the JPEG, or None."""
    i = 2
    while i + 9 < len(jpeg) and jpeg[i] == 0xFF:
        marker = jpeg[i + 1]
        length = struct.unpack(">H", jpeg[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", jpeg[i + 5:i + 9])
            return width, height
        i += 2 + length
    return None


def add_exif(jpeg, taken, location=None, place=None, seconds=None, iso=None):
    """Returns the JPEG with an EXIF block added. The image data is not recompressed."""
    stamp = taken.strftime("%Y:%m:%d %H:%M:%S")

    main = {
        0x010F: _ascii(CAMERA_MAKE),
        0x0110: _ascii(CAMERA_MODEL),
        0x0131: _ascii(SOFTWARE),
        0x0132: _ascii(stamp),
        0x8769: _long(0),                      # pointer to the photo details, filled in below
    }
    if place:
        main[0x010E] = _ascii("Taken at " + place)
    if location:
        main[0x8825] = _long(0)                # pointer to the GPS details

    photo = {
        0x9000: (UNDEFINED, b"0232"),          # EXIF version
        0x9003: _ascii(stamp),                 # date taken
        0x9004: _ascii(stamp),
    }
    if seconds:
        if seconds < 1:
            photo[0x829A] = _rational(1, max(1, round(1 / seconds)))     # shutter speed
        else:
            photo[0x829A] = _rational(round(seconds * 10), 10)
    if iso:
        photo[0x8827] = (SHORT, struct.pack("<H", min(iso, 65535)))
    if LENS_F_NUMBER:
        photo[0x829D] = _rational(round(LENS_F_NUMBER * 10), 10)         # aperture
    if seconds or iso:
        photo[0x9286] = (UNDEFINED, b"ASCII\x00\x00\x00" + ESTIMATE_NOTE.encode("ascii"))
    size = jpeg_size(jpeg)
    if size:
        photo[0xA002] = _long(size[0])
        photo[0xA003] = _long(size[1])

    photo_at = 8 + len(_ifd(main, 8))
    photo_block = _ifd(photo, photo_at)
    main[0x8769] = _long(photo_at)

    gps_block = b""
    if location:
        lat, lon = location
        gps = {
            0x0000: (BYTE, bytes([2, 3, 0, 0])),
            0x0001: _ascii("N" if lat >= 0 else "S"),
            0x0002: _degrees(lat),
            0x0003: _ascii("E" if lon >= 0 else "W"),
            0x0004: _degrees(lon),
        }
        gps_at = photo_at + len(photo_block)
        gps_block = _ifd(gps, gps_at)
        main[0x8825] = _long(gps_at)

    tiff = b"II*\x00" + struct.pack("<I", 8) + _ifd(main, 8) + photo_block + gps_block
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload

    # Keep the other header segments, dropping any EXIF block that is already there.
    if jpeg[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    kept = b""
    i = 2
    while i + 4 <= len(jpeg) and jpeg[i] == 0xFF and 0xE0 <= jpeg[i + 1] <= 0xEF:
        length = struct.unpack(">H", jpeg[i + 2:i + 4])[0]
        segment = jpeg[i:i + 2 + length]
        if not (jpeg[i + 1] == 0xE1 and segment[4:10] == b"Exif\x00\x00"):
            kept += segment
        i += 2 + length
    return b"\xff\xd8" + app1 + kept + jpeg[i:]


def tag_existing(folder, location, place):
    """Adds EXIF to every JPEG already in the folder, in place."""
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in (".jpg", ".jpeg"))
    if not files:
        print(f"No JPEG files in {folder}")
        return
    for path in files:
        match = re.search(r"(\d{8})-(\d{6})", path.name)
        if match:
            taken = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
        else:
            taken = datetime.fromtimestamp(path.stat().st_mtime)
        try:
            path.write_bytes(add_exif(path.read_bytes(), taken, location, place))
            print(f"Tagged {path.name}  ({taken:%Y-%m-%d %H:%M:%S})")
        except ValueError as e:
            print(f"Skipped {path.name}: {e}")


# ---------- reading a single key without pressing Enter ----------

if sys.platform == "win32":
    import msvcrt

    class Keys:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def read(self):
            return msvcrt.getwch()
else:
    import termios
    import tty

    class Keys:
        def __enter__(self):
            self.fd = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
            return self

        def __exit__(self, *exc):
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)

        def read(self):
            return sys.stdin.read(1)


# ---------- talking to the board ----------

def find_port(list_ports):
    ports = list(list_ports.comports())
    matches = [p for p in ports if p.vid == ESPRESSIF_USB_VENDOR_ID]
    if len(matches) == 1:
        return matches[0].device
    listing = "\n".join(f"  {p.device}  {p.description}" for p in ports) or "  (none)"
    if not matches:
        sys.exit("Could not find the board. Is it plugged in with a data cable?\n"
                 f"Ports seen:\n{listing}\n"
                 "If one of these is the board, run again with --port <name>.")
    sys.exit(f"More than one possible board. Run again with --port <name>:\n{listing}")


def read_reply_line(ser, seconds):
    """Returns the next line starting with a known keyword, skipping anything else."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        line = ser.readline().decode("ascii", errors="replace").strip()
        if line.startswith(("IMG ", "ERR ", "PONG")):
            return line
    return ""


def check_board(ser):
    ser.reset_input_buffer()
    ser.write(b"p")
    reply = read_reply_line(ser, 3)
    if not reply.startswith("PONG"):
        sys.exit("The board is not answering. Check that UsbCamera.ino is uploaded, "
                 "then press the RESET button on the board and run this again.")
    if "nocamera" in reply:
        sys.exit("The board answered, but its camera did not start. Check the ribbon "
                 "cable and that PSRAM is set to OPI PSRAM, then upload again.")


def take_photo(ser):
    """Returns (JPEG bytes, sensor readings). Raises RuntimeError with a readable reason on failure."""
    ser.reset_input_buffer()
    ser.write(b"c")
    header = read_reply_line(ser, 10)
    if not header:
        raise RuntimeError("no reply from the board")
    if header.startswith("ERR "):
        raise RuntimeError(header[4:])
    if not header.startswith("IMG "):
        raise RuntimeError(f"unexpected reply: {header}")
    try:
        size = int(header.split()[1])
    except (IndexError, ValueError):
        raise RuntimeError(f"unexpected reply: {header}")
    if not 0 < size <= MAX_IMAGE_BYTES:
        raise RuntimeError(f"implausible image size: {size} bytes")
    info = {}
    for part in header.split()[2:]:
        name, _, value = part.partition("=")
        try:
            info[name] = int(value)
        except ValueError:
            pass

    data = bytearray()
    deadline = time.time() + 20
    while len(data) < size and time.time() < deadline:
        data += ser.read(size - len(data))
    if len(data) != size:
        raise RuntimeError(f"transfer cut short ({len(data)} of {size} bytes)")
    if data[:2] != b"\xff\xd8":
        raise RuntimeError("received data is not a JPEG")
    return bytes(data), info


# ---------- main ----------

def parse_location(text):
    try:
        lat, lon = (float(part) for part in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError('use "latitude,longitude", for example 51.5359,-0.0851')
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise argparse.ArgumentTypeError("latitude must be -90 to 90 and longitude -180 to 180")
    return lat, lon


def main():
    parser = argparse.ArgumentParser(description="Take photos with the space bar.")
    parser.add_argument("--port", help="serial port of the board (found automatically if omitted)")
    parser.add_argument("--folder", default="photos", help="where to save photos (default: ./photos)")
    parser.add_argument("--location", type=parse_location, metavar="LAT,LON",
                        help="GPS position to write into the photos")
    parser.add_argument("--place", help="place name to write into the photo description")
    parser.add_argument("--no-location", action="store_true",
                        help="do not write any location into the photos")
    parser.add_argument("--tag-existing", action="store_true",
                        help="add EXIF to the photos already in the folder, then exit")
    args = parser.parse_args()

    if args.no_location:
        location, place = None, None
    elif args.location:
        location, place = args.location, args.place
    else:
        location, place = DEFAULT_LOCATION, args.place or DEFAULT_PLACE

    folder = Path(args.folder).expanduser().resolve()
    folder.mkdir(parents=True, exist_ok=True)

    if args.tag_existing:
        tag_existing(folder, location, place)
        return

    try:
        import serial
        from serial.tools import list_ports
    except ImportError:
        sys.exit("pyserial is not installed. Run:  pip install pyserial")

    port = args.port or find_port(list_ports)
    try:
        ser = serial.Serial(port, 115200, timeout=1)
    except serial.SerialException as e:
        sys.exit(f"Could not open {port}: {e}\n"
                 "Close the Arduino Serial Monitor if it is open, then try again.")

    with ser:
        time.sleep(2)                    # the board may restart when the port opens
        check_board(ser)
        print(f"Board found on {port}")
        print(f"Saving photos to {folder}")
        print(f"Location tag: {place or location or 'none'}")
        print("Press SPACE to take a photo, Q to quit.\n")

        with Keys() as keys:
            while True:
                key = keys.read()
                if key in ("q", "Q", "\x03"):
                    break
                if key != " ":
                    continue
                print("Capturing...", end="", flush=True)
                try:
                    jpeg, info = take_photo(ser)
                except (RuntimeError, serial.SerialException) as e:
                    print(f"\rFailed: {e}. Press SPACE to try again.")
                    continue
                taken = datetime.now()
                seconds, iso = exposure_from_sensor(info)
                jpeg = add_exif(jpeg, taken, location, place, seconds, iso)
                name = taken.strftime("photo-%Y%m%d-%H%M%S-%f")[:-3] + ".jpg"
                (folder / name).write_bytes(jpeg)
                print(f"\rSaved {name}  ({len(jpeg) // 1024} KB)  {describe_exposure(seconds, iso)}")

    print("Done.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nDone.")
