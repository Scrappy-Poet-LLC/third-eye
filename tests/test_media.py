import array
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

import _path  # noqa: F401
from bridge import media

HEIC = Path.home() / "scratch" / "image.HEIC"
JPG = Path.home() / "scratch" / "image2.JPG"
HAVE_TOOLS = bool(shutil.which("sips") and shutil.which("exiftool"))


def head(path: Path) -> bytes:
    with open(path, "rb") as f:
        return f.read(64)


FIXTURE = Path(__file__).parent / "fixtures" / "camera" / "photo.jpg"  # a plain JPEG, no EXIF


@unittest.skipUnless(HAVE_TOOLS, "sips/exiftool missing")
class Decodable(unittest.TestCase):
    """Uploads are accepted in any format macOS decodes; the content decides, never the name."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def convert(self, fmt: str, name: str) -> Path:
        out = self.dir / name
        subprocess.run(["sips", "-s", "format", fmt, str(FIXTURE), "--out", str(out)],
                       capture_output=True, check=True)
        # camera settings, written as a camera or photo editor would have
        subprocess.run(["exiftool", "-q", "-q", "-overwrite_original", "-ExposureTime=1/60", "-FNumber=2.8",
                        "-ISO=200", str(out)], capture_output=True, check=True)
        return out

    def test_image_formats(self):
        for fmt, name, ext in [("jpeg", "a.jpg", "jpg"), ("png", "a.png", "png"), ("tiff", "a.tiff", "tif"),
                               ("heic", "a.heic", "heic")]:
            with self.subTest(fmt=fmt):
                path = self.convert(fmt, name)
                self.assertTrue(media.decodable(path))
                exif = media.read_exif(path)
                self.assertEqual(media.file_ext(exif), ext)
                self.assertIsNotNone(exif.get("ExposureTime"), exif)  # settings survive -> no 422

    def test_name_is_ignored(self):
        path = self.dir / "photo.upload"
        path.write_bytes(FIXTURE.read_bytes())
        self.assertTrue(media.decodable(path))
        self.assertEqual(media.file_ext(media.read_exif(path)), "jpg")

    def test_not_images(self):
        data = FIXTURE.read_bytes()
        cases = {
            "empty": b"",
            "text": b"hello world" * 10,
            # cut before the frame header; a JPEG cut later still reports its size here and fails
            # later, in normalise, as a run error
            "truncated jpeg": data[:200],
            "pdf": b"%PDF-1.4\n%%EOF\n",
            "html": b"<html><script>alert(1)</script>",
            "mp4 header": b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 64,
        }
        for label, blob in cases.items():
            with self.subTest(label):
                path = self.dir / "junk.upload"
                path.write_bytes(blob)
                self.assertFalse(media.decodable(path))

    def test_missing_file(self):
        self.assertFalse(media.decodable(self.dir / "nope.upload"))


class FileExt(unittest.TestCase):
    def test_values(self):
        self.assertEqual(media.file_ext({"FileTypeExtension": "JPG"}), "jpg")
        self.assertEqual(media.file_ext({"FileTypeExtension": "dng"}), "dng")
        self.assertEqual(media.file_ext({}), "img")
        self.assertEqual(media.file_ext({"FileTypeExtension": "../x"}), "img")
        self.assertEqual(media.file_ext({"FileTypeExtension": 7}), "7")


class RedactGps(unittest.TestCase):
    def test_rounds_and_drops(self):
        exif = {"ISO": 50, "GPSLatitude": 51.534567, "GPSLongitude": -0.071234,
                "GPSAltitude": 30.2, "GPSPosition": "51.534567 -0.071234", "Make": "Apple"}
        safe = media.redact_gps(exif)
        self.assertEqual(safe, {"ISO": 50, "Make": "Apple", "approx_lat": 51.5, "approx_lon": -0.1})
        self.assertFalse(any(k.startswith("GPS") for k in safe))
        self.assertIn("GPSLatitude", exif)  # input not mutated

    def test_no_gps(self):
        self.assertEqual(media.redact_gps({"ISO": 100}), {"ISO": 100})

    def test_partial_or_bad_gps(self):
        self.assertEqual(media.redact_gps({"GPSLatitude": 51.5}), {})
        self.assertEqual(media.redact_gps({"GPSLatitude": "51 deg", "GPSLongitude": 0.1}), {})


@unittest.skipUnless(HAVE_TOOLS, "sips/exiftool missing")
@unittest.skipUnless(JPG.exists(), "sample JPEG missing")
class Normalise(unittest.TestCase):
    def test_orientation_6_jpeg(self):
        exif = media.read_exif(JPG)
        self.assertEqual(exif.get("Orientation"), 6)
        self.assertIn("GPSLatitude", exif)
        with tempfile.TemporaryDirectory() as d:
            dst = Path(d) / "image.jpg"
            media.normalise(JPG, dst, exif.get("Orientation"))
            self.assertEqual(head(dst)[:3], b"\xff\xd8\xff")
            out = subprocess.run(
                ["exiftool", "-j", "-n", "-a", "-G1", "-ImageWidth", "-ImageHeight", "-Orientation",
                 "-gps:all", "-ICC_Profile:ProfileDescription", str(dst)],
                capture_output=True, text=True, check=True).stdout
            import json
            info = json.loads(out)[0]
            w, h = info["File:ImageWidth"], info["File:ImageHeight"]
            self.assertLess(w, h, "should be portrait after rotating 90")
            self.assertEqual(max(w, h), 1568)
            self.assertFalse([k for k in info if "Orientation" in k], info)
            self.assertFalse([k for k in info if "GPS" in k], info)
            # broader: no GPS anywhere
            allout = subprocess.run(["exiftool", "-a", "-G1", "-s", str(dst)],
                                    capture_output=True, text=True, check=True).stdout
            self.assertNotIn("GPS", allout)
            self.assertNotIn("Orientation", allout)
            # original untouched
            self.assertEqual(media.read_exif(JPG).get("Orientation"), 6)

    @unittest.skipUnless(HEIC.exists(), "sample HEIC missing")
    def test_heic_orientation_1(self):
        exif = media.read_exif(HEIC)
        with tempfile.TemporaryDirectory() as d:
            dst = Path(d) / "image.jpg"
            media.normalise(HEIC, dst, exif.get("Orientation"))
            self.assertEqual(head(dst)[:3], b"\xff\xd8\xff")
            allout = subprocess.run(["exiftool", "-a", "-G1", "-s", "-n", str(dst)],
                                    capture_output=True, text=True, check=True).stdout
            self.assertNotIn("GPS", allout)
            self.assertNotIn("Orientation", allout)
            dims = subprocess.run(["exiftool", "-j", "-n", "-ImageWidth", "-ImageHeight", str(dst)],
                                  capture_output=True, text=True, check=True).stdout
            import json
            info = json.loads(dims)[0]
            self.assertLess(info["ImageWidth"], info["ImageHeight"])


def _bmp(path: Path, grid, block: int) -> None:
    """24-bit grey BMP: one block x block square per grid cell."""
    import struct
    h, w = len(grid) * block, len(grid[0]) * block
    row = (w * 3 + 3) // 4 * 4
    data = b""
    for y in range(h - 1, -1, -1):
        r = b"".join(bytes([grid[y // block][x // block]] * 3) for x in range(w))
        data += r + b"\0" * (row - len(r))
    hdr = b"BM" + struct.pack("<IHHI", 54 + len(data), 0, 0, 54) + struct.pack(
        "<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(data), 2835, 2835, 0, 0)
    path.write_bytes(hdr + data)


def _read_grid(path: Path, rows: int, cols: int, scratch: Path):
    """Sample the centre of each cell of a rows x cols grid (any size, via a BMP copy)."""
    import struct
    bmp = scratch / "read.bmp"
    subprocess.run(["sips", "-s", "format", "bmp", str(path), "--out", str(bmp)], capture_output=True, check=True)
    b = bmp.read_bytes()
    off = struct.unpack_from("<I", b, 10)[0]
    w, h = struct.unpack_from("<ii", b, 18)
    bpp = struct.unpack_from("<H", b, 28)[0] // 8
    top_down, h = h < 0, abs(h)
    stride = (w * bpp + 3) // 4 * 4
    if (h > w) != (rows > cols):
        return None  # wrong aspect: rotated the wrong way
    def px(x, y):
        return b[off + (y if top_down else h - 1 - y) * stride + x * bpp]
    return [[round(px(int((c + .5) * w / cols), int((r + .5) * h / rows)) / 40) for c in range(cols)]
            for r in range(rows)]


@unittest.skipUnless(HAVE_TOOLS, "sips/exiftool missing")
class NormaliseOrientation(unittest.TestCase):
    """Every EXIF Orientation value comes out upright and unmirrored."""

    UPRIGHT = [[0, 1, 2], [3, 4, 5]]  # what the viewer should see

    @staticmethod
    def stored(orientation):
        """The pixel grid a camera would store so that EXIF `orientation` displays UPRIGHT."""
        u = NormaliseOrientation.UPRIGHT
        R, C = len(u), len(u[0])
        # display(stored) == upright; invert the EXIF display transform per value.
        if orientation in (1, 2, 3, 4):
            g = [[None] * C for _ in range(R)]
            for r in range(R):
                for c in range(C):
                    rr = R - 1 - r if orientation in (3, 4) else r
                    cc = C - 1 - c if orientation in (2, 3) else c
                    g[rr][cc] = u[r][c]
            return g
        g = [[None] * R for _ in range(C)]  # stored is C rows x R cols
        for r in range(R):
            for c in range(C):
                # stored (sr, sc) displays at upright (r, c): 5 transpose, 6 rot90cw, 7 transverse, 8 rot270cw
                sr, sc = {5: (c, r), 6: (C - 1 - c, r), 7: (C - 1 - c, R - 1 - r), 8: (c, R - 1 - r)}[orientation]
                g[sr][sc] = u[r][c]
        return g

    def test_all_orientations(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for o in range(1, 9):
                with self.subTest(orientation=o):
                    src = d / f"src{o}.bmp"
                    _bmp(src, [[v * 40 for v in row] for row in self.stored(o)], 24)
                    dst = d / f"out{o}.jpg"
                    media.normalise(src, dst, o)
                    self.assertEqual(_read_grid(dst, 2, 3, d), self.UPRIGHT)
                    self.assertEqual([p.name for p in d.iterdir() if p.name.startswith(".")], [],
                                     "temp file left behind")


def write_wav(path: Path, samples, channels=1, rate=44100):
    a = array.array("h", samples)
    if sys.byteorder == "big":
        a.byteswap()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(a.tobytes())


def read_wav(path: Path):
    with wave.open(str(path), "rb") as w:
        params = w.getparams()
        a = array.array("h", w.readframes(params.nframes))
    if sys.byteorder == "big":
        a.byteswap()
    return params, a


def sine(amp, n=44100, freq=440.0, rate=44100, channels=1):
    out = []
    for i in range(n):
        v = int(round(amp * 32767 * math.sin(2 * math.pi * freq * i / rate)))
        out.extend([v] * channels)
    return out


def rms_db(a, start=0, end=None):
    seg = a[start:end]
    return 20 * math.log10(math.sqrt(sum(s * s for s in seg) / len(seg)) / 32768)


def peak_db(a):
    return 20 * math.log10(max(abs(s) for s in a) / 32768)


class Level(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_level(self, samples, channels=1):
        src, dst = self.dir / "in.wav", self.dir / "out.wav"
        write_wav(src, samples, channels)
        stats = media.level(src, dst)
        params, out = read_wav(dst)
        self.assertEqual(params.nchannels, channels)
        self.assertEqual(params.nframes, len(samples) // channels)
        self.assertEqual(params.framerate, 44100)
        return stats, out

    def test_quiet_is_boosted_to_rms_target(self):
        stats, out = self.run_level(sine(0.01))  # ~ -43 dBFS RMS
        self.assertGreater(stats["gain_db"], 20)
        fade = int(0.15 * 44100)
        self.assertAlmostEqual(rms_db(out, 0, len(out) - fade), -18.0, delta=0.2)
        self.assertAlmostEqual(stats["out_rms_db"], -18.0, delta=0.1)
        self.assertLessEqual(peak_db(out), -1.0 + 0.01)

    def test_loud_is_attenuated_and_under_ceiling(self):
        # full-scale square wave (~0 dBFS RMS): pulled down to the RMS target, peak stays under -1 dBFS
        loud = [(32000 if (i // 50) % 2 else -32000) for i in range(44100)]
        stats, out = self.run_level(loud)
        self.assertLess(stats["gain_db"], -15)
        self.assertAlmostEqual(stats["out_rms_db"], -18.0, delta=0.1)
        self.assertLessEqual(peak_db(out), -1.0 + 0.01)
        self.assertNotIn(32767, out)
        self.assertNotIn(-32768, out)

    def test_peaky_signal_limited_by_ceiling(self):
        # mostly quiet with one full-scale spike: RMS target wants big gain, ceiling must win
        samples = sine(0.01)
        samples[1000] = 32000
        stats, out = self.run_level(samples)
        self.assertLessEqual(max(abs(s) for s in out), round(32768 * 10 ** (-1 / 20)) + 1)
        self.assertLess(stats["out_rms_db"], -18.0)
        self.assertAlmostEqual(stats["out_peak_db"], -1.0, delta=0.05)

    def test_fade_out_ends_at_zero(self):
        stats, out = self.run_level(sine(0.3, freq=100.0))
        self.assertLessEqual(abs(out[-1]), 1)
        # last 150 ms is decaying relative to the body
        fade = int(0.15 * 44100)
        self.assertLess(rms_db(out, len(out) - fade // 4), rms_db(out, 0, len(out) - fade) - 6)

    def test_stereo_fade_both_channels(self):
        stats, out = self.run_level(sine(0.3, n=22050, freq=100.0, channels=2), channels=2)
        self.assertLessEqual(abs(out[-1]), 1)
        self.assertLessEqual(abs(out[-2]), 1)

    def test_silence(self):
        stats, out = self.run_level([0] * 4410)
        self.assertEqual(stats["gain_db"], 0.0)
        self.assertIsNone(stats["in_rms_db"])
        self.assertTrue(all(s == 0 for s in out))

    def test_rejects_non_16_bit(self):
        src = self.dir / "in24.wav"
        with wave.open(str(src), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(3)
            w.setframerate(44100)
            w.writeframes(b"\x00" * 300)
        with self.assertRaises(ValueError):
            media.level(src, self.dir / "out.wav")


if __name__ == "__main__":
    unittest.main()
