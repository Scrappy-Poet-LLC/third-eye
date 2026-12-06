"""USB camera (bridge/camera.py) against a simulated board on a pty: no hardware.

The serial tests need pyserial: run them with the project venv,
    .venv/bin/python -m unittest discover -s tests
(they are skipped under a python without it).
"""
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import _path

sys.path.insert(0, str(_path.REPO / "bridge"))  # flat imports, as when run by server.py
import camera  # noqa: E402
import exif_map  # noqa: E402
import media  # noqa: E402
from sim_board import PHOTO, PREVIEW_FRAMES, SimBoard  # noqa: E402

HAVE_SERIAL = camera.serial is not None
HAVE_EXIFTOOL = bool(shutil.which("exiftool"))


def wait_until(pred, timeout=5.0, step=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


class Parser(unittest.TestCase):
    """The byte-stream parser on its own (no serial port needed)."""

    def test_packets_split_across_reads(self):
        p = camera.PacketParser()
        frame = PREVIEW_FRAMES[0]
        stream = b"PONG ok\r\n" + b"FRM %d\n" % len(frame) + frame + b"IMG %d exp16=8000 vts=1000 frame_us=66666 gain16=32\n" % len(PHOTO) + PHOTO + b"ERR capture failed\r\n"
        out = []
        for i in range(0, len(stream), 997):
            out += p.feed(stream[i:i + 997], now=0)
        self.assertEqual([k for k, _, _ in out], ["PONG", "FRM", "IMG", "ERR"])
        self.assertEqual(out[0][1], "ok")
        self.assertEqual(out[1][1], frame)
        self.assertEqual(out[2][1], PHOTO)
        self.assertEqual(out[2][2], {"exp16": 8000, "vts": 1000, "frame_us": 66666, "gain16": 32})
        self.assertEqual(out[3][1], "capture failed")

    def test_garbage_and_glued_headers(self):
        p = camera.PacketParser()
        frame = PREVIEW_FRAMES[1]
        out = p.feed(b"\x00\xffboot noise\r\nFRM abc\nFRM 0\nFRM 999999999\n\x13\x37FRM %d\n" % len(frame) + frame)
        self.assertEqual([(k, d) for k, d, _ in out], [("FRM", frame)])
        self.assertGreaterEqual(p.dropped, 2)

    def test_cut_short_frame_resyncs_on_next_header(self):
        p = camera.PacketParser()
        a, b = PREVIEW_FRAMES[2], PREVIEW_FRAMES[3]
        out = p.feed(b"FRM %d\n" % len(a) + a[:len(a) // 2] + b"FRM %d\n" % len(b) + b + b"FRM %d\n" % len(a) + a)
        self.assertEqual([d for _, d, _ in out], [b, a])
        self.assertEqual(p.dropped, 1)

    def test_body_not_jpeg_is_dropped(self):
        p = camera.PacketParser()
        a = PREVIEW_FRAMES[4]
        out = p.feed(b"FRM 10\n0123456789" + b"FRM %d\n" % len(a) + a)
        self.assertEqual([d for _, d, _ in out], [a])

    def test_damaged_photo_is_reported_lost(self):
        # every 'c' gets one reply, even a damaged one, so late replies can be matched up
        p = camera.PacketParser()
        a = PREVIEW_FRAMES[1]
        out = p.feed(b"IMG %d exp16=1\n" % len(PHOTO) + PHOTO[:500] + b"FRM %d\n" % len(a) + a
                     + b"IMG %d\n" % len(PHOTO) + PHOTO)
        self.assertEqual([k for k, _, _ in out], ["LOST", "FRM", "IMG"])
        out = p.feed(b"IMG 10\n0123456789")
        self.assertEqual([k for k, _, _ in out], ["LOST"])
        self.assertEqual(p.feed(b"IMG %d\n" % len(PHOTO) + PHOTO[:100], now=0), [])
        self.assertEqual([k for k, _, _ in p.feed(b"", now=camera.IMG_BODY_S + 1)], ["LOST"])

    def test_stalled_body_times_out(self):
        p = camera.PacketParser()
        a = PREVIEW_FRAMES[5]
        self.assertEqual(p.feed(b"FRM %d\n" % len(a) + a[:100], now=0), [])
        self.assertEqual(p.feed(b"", now=camera.FRM_BODY_S + 1), [])
        self.assertEqual(p.feed(b"FRM %d\n" % len(a) + a, now=camera.FRM_BODY_S + 2)[0][1], a)


class Exposure(unittest.TestCase):
    """The camera's photo must always carry a shutter speed and ISO (POST /api/runs requires them)."""

    def test_good_readings_used_as_is(self):
        self.assertEqual(camera.exposure({"exp16": 8000, "vts": 1000, "frame_us": 66666, "gain16": 32})[1:],
                         (200, False))

    def test_fallbacks(self):
        cases = [
            # frame period not timed (VSYNC too slow at full res in a dim room)
            ({"exp16": 8000, "vts": 1000, "frame_us": 0, "gain16": 32}, camera.NOMINAL_EXPOSURE_S, 200),
            # a register read failed
            ({"exp16": -1, "vts": 1000, "frame_us": 500000, "gain16": -1}, 0.5, camera.kit.BASE_ISO),
            # exposure longer than 1.1 frames: the kit refuses it; one frame is the best guess
            ({"exp16": 16 * 2000, "vts": 1000, "frame_us": 100000, "gain16": 16}, 0.1, 100),
            ({}, camera.NOMINAL_EXPOSURE_S, camera.kit.BASE_ISO),
        ]
        for info, seconds, iso in cases:
            with self.subTest(info=info):
                got = camera.exposure(info)
                self.assertAlmostEqual(got[0], seconds, places=6)
                self.assertEqual(got[1:], (iso, True))


class NoPyserial(unittest.TestCase):
    def test_offline_with_clear_error(self):
        with mock.patch.object(camera, "serial", None), mock.patch.object(camera, "list_ports", None):
            cam = camera.Camera(find=lambda: "/dev/null")
            cam.start()  # no thread, nothing raised
            st = cam.status()
            self.assertFalse(st["connected"])
            self.assertIsNone(st["port"])
            self.assertIn("pyserial is not installed", st["error"])
            self.assertIsNone(cam.wait_frame(-1, 0.05))
            with self.assertRaises(camera.CameraOffline):
                cam.capture()
            with self.assertRaises(camera.CameraError):
                camera.discover()
            cam.stop()


@unittest.skipUnless(HAVE_SERIAL, "pyserial not installed (use .venv/bin/python)")
class SimulatedBoard(unittest.TestCase):
    def setUp(self):
        self.board = SimBoard().start()
        self.cam = camera.Camera(find=self.board.find, boot_wait=0.05, retry_s=0.1, capture_timeout=3,
                                 silence_s=0.5)

    def tearDown(self):
        self.cam.stop()
        self.board.unplug()

    def connect(self):
        self.cam.start()
        self.assertTrue(wait_until(lambda: self.cam.connected, 5), self.cam.status())

    def test_connects_and_streams_preview(self):
        self.connect()
        st = self.cam.status()
        self.assertEqual(st, {"connected": True, "port": self.board.path, "error": None})
        self.assertEqual(self.board.commands[:3], ["s", "p", "v"])
        seq, seen = -1, []
        for _ in range(5):
            got = self.cam.wait_frame(seq, 2)
            self.assertIsNotNone(got)
            self.assertGreater(got[0], seq)
            seq = got[0]
            seen.append(got[1])
        self.assertTrue(all(f in PREVIEW_FRAMES for f in seen))
        self.assertGreater(len(set(seen)), 1)  # it is live: frames change

    def test_skips_garbage_and_damaged_frames(self):
        self.connect()
        self.board.inject_garbage()
        self.board.damage_next_frame()
        start = self.cam.frames
        self.assertTrue(wait_until(lambda: self.cam.frames >= start + 10, 5))
        self.assertTrue(self.cam.connected)
        got = self.cam.wait_frame(-1, 1)
        self.assertIn(got[1], PREVIEW_FRAMES)

    def test_capture_with_interleaved_frames_and_exif(self):
        self.connect()
        frames_before = self.cam.frames
        jpeg, info = self.cam.capture()
        self.assertGreaterEqual(self.cam.frames, frames_before + 2)  # FRM packets arrived before the IMG
        self.assertEqual(jpeg[:2], b"\xff\xd8")
        self.assertIn(PHOTO[2:], jpeg)  # image data untouched, EXIF added in front
        self.assertAlmostEqual(info["seconds"], 1 / 30, places=4)
        self.assertEqual(info["iso"], 200)
        self.assertTrue(self.cam.connected)  # preview carries on
        n = self.cam.frames
        self.assertTrue(wait_until(lambda: self.cam.frames > n + 3, 3))

        if not HAVE_EXIFTOOL:
            self.skipTest("exiftool missing")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shot.jpg"
            path.write_bytes(jpeg)
            exif = media.read_exif(path)
        exif_map.require_settings(exif)  # what POST /api/runs checks
        self.assertAlmostEqual(exif["ExposureTime"], 1 / 30, places=4)
        self.assertEqual(exif["ISO"], 200)
        self.assertEqual(exif["FNumber"], 2)
        self.assertNotIn("GPSLatitude", exif)  # no location, ever
        self.assertEqual(exif["Make"], "Seeed Studio")
        exif_map.describe(exif)

    def test_board_error(self):
        self.connect()
        self.board.err_next_capture = "capture failed"
        with self.assertRaises(camera.CameraError) as ctx:
            self.cam.capture()
        self.assertNotIsInstance(ctx.exception, (camera.CaptureTimeout, camera.CameraOffline))
        self.assertIn("capture failed", ctx.exception.message)
        self.assertTrue(self.cam.connected)
        jpeg, _ = self.cam.capture()  # and the next one works
        self.assertEqual(jpeg[:2], b"\xff\xd8")

    def test_capture_timeout(self):
        self.cam.capture_timeout = 0.5
        self.cam.stale_reply_s = 0.3  # a reply that never comes stops being expected after this
        self.connect()
        self.board.ignore_captures = True
        t = time.monotonic()
        with self.assertRaises(camera.CaptureTimeout):
            self.cam.capture()
        self.assertLess(time.monotonic() - t, 2)
        self.assertTrue(self.cam.connected)  # preview frames kept it alive
        self.board.ignore_captures = False
        time.sleep(0.3)
        jpeg, _ = self.cam.capture()
        self.assertEqual(jpeg[:2], b"\xff\xd8")

    def test_late_photo_is_not_given_to_the_next_capture(self):
        self.cam.silence_s = 5  # timing-sensitive: no preview restarts or reconnects mid-test
        self.cam.capture_timeout = 0.5
        self.board.tag_captures = True
        self.board.capture_delay = 0.9  # the board answers, but after the bridge gave up
        self.connect()
        with self.assertRaises(camera.CaptureTimeout):
            self.cam.capture()
        self.board.capture_delay = 0.1
        _, info = self.cam.capture()  # pressed again before the late photo arrived
        self.assertEqual(info["n"], 2)  # its own photo, not the first press's

    def test_late_error_is_not_given_to_the_next_capture(self):
        self.cam.silence_s = 5  # timing-sensitive: no preview restarts or reconnects mid-test
        self.cam.capture_timeout = 0.5
        self.board.tag_captures = True
        self.board.capture_delay = 0.9
        self.board.err_next_capture = "capture failed"
        self.connect()
        with self.assertRaises(camera.CaptureTimeout):
            self.cam.capture()
        self.board.capture_delay = 0.1
        _, info = self.cam.capture()
        self.assertEqual(info["n"], 2)

    def test_missing_exposure_readings_still_give_a_usable_photo(self):
        self.board.photo_info = "exp16=-1 vts=-1 frame_us=0 gain16=-1"
        self.connect()
        jpeg, info = self.cam.capture()
        self.assertTrue(info["estimated"])
        self.assertAlmostEqual(info["seconds"], camera.NOMINAL_EXPOSURE_S)
        self.assertEqual(info["iso"], camera.kit.BASE_ISO)
        if not HAVE_EXIFTOOL:
            self.skipTest("exiftool missing")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shot.jpg"
            path.write_bytes(jpeg)
            exif = media.read_exif(path)
        exif_map.require_settings(exif)  # what pipeline.accept checks: no 422

    def test_stale_frame_not_served_as_fresh(self):
        self.cam.silence_s = 5  # timing-sensitive: no preview restarts or reconnects mid-test
        self.connect()
        self.assertIsNotNone(self.cam.wait_frame(-1, 2, max_age=1))
        self.board.stall_preview = True  # connected, but no more frames
        time.sleep(0.4)
        self.assertIsNotNone(self.cam.wait_frame(-1, 0.1))  # still cached
        self.assertIsNone(self.cam.wait_frame(-1, 0.2, max_age=0.3))  # but not fresh
        self.board.stall_preview = False
        self.assertIsNotNone(self.cam.wait_frame(-1, 2, max_age=0.3))  # a new frame is

    def test_one_capture_at_a_time(self):
        self.board.capture_delay = 0.5
        self.connect()
        errors = []
        th = threading.Thread(target=lambda: self.cam.capture())
        th.start()
        time.sleep(0.1)
        try:
            self.cam.capture()
        except camera.CameraBusy as e:
            errors.append(e)
        th.join()
        self.assertEqual(len(errors), 1)

    def test_unplug_and_replug(self):
        self.connect()
        first_port = self.board.path
        self.board.unplug()
        self.assertTrue(wait_until(lambda: not self.cam.connected, 3))
        st = self.cam.status()
        self.assertFalse(st["connected"])
        self.assertTrue(st["error"])
        self.assertIsNone(self.cam.wait_frame(-1, 0.1))
        with self.assertRaises(camera.CameraOffline):
            self.cam.capture()
        self.board.plug()
        self.assertTrue(wait_until(lambda: self.cam.connected, 5), self.cam.status())
        self.assertEqual(self.cam.status()["port"], self.board.path)
        self.assertNotEqual(first_port, None)
        self.assertIsNotNone(self.cam.wait_frame(-1, 2))

    def test_unplug_during_capture(self):
        self.board.capture_delay = 1.0
        self.connect()
        threading.Timer(0.2, self.board.unplug).start()
        with self.assertRaises(camera.CameraOffline):
            self.cam.capture()

    def test_stream_waiter_released_on_disconnect(self):
        self.connect()
        self.assertIsNotNone(self.cam.wait_frame(-1, 2))
        self.board.frame_interval = 60  # no more frames
        time.sleep(0.3)
        seq = self.cam.wait_frame(-1, 1)[0]  # the last frame there will be
        got = []
        th = threading.Thread(target=lambda: got.append(self.cam.wait_frame(seq, 10)))
        th.start()
        time.sleep(0.1)
        self.board.unplug()
        th.join(5)
        self.assertFalse(th.is_alive())
        self.assertEqual(got, [None])

    def test_camera_not_started(self):
        self.board.camera_ok = False
        self.cam.start()
        self.assertTrue(wait_until(lambda: "did not start" in (self.cam.status()["error"] or ""), 5),
                        self.cam.status())
        self.assertFalse(self.cam.connected)

    def test_not_found_then_plugged_in(self):
        self.board.unplug()
        self.cam.start()
        self.assertTrue(wait_until(lambda: "not found" in (self.cam.status()["error"] or ""), 3))
        self.board.plug()
        self.assertTrue(wait_until(lambda: self.cam.connected, 5))

    def test_stop_sends_s_and_closes(self):
        self.connect()
        self.cam.stop()
        self.assertFalse(self.cam.connected)
        self.assertTrue(wait_until(lambda: self.board.commands[-1:] == ["s"], 2), self.board.commands[-5:])
        self.assertFalse(self.cam._thread.is_alive())


class Discover(unittest.TestCase):
    def test_messages(self):
        class Port:
            def __init__(self, dev, vid):
                self.device, self.vid, self.description = dev, vid, "x"

        class LP:
            def __init__(self, ports):
                self.ports = ports

            def comports(self):
                return self.ports

        vid = camera.kit.ESPRESSIF_USB_VENDOR_ID
        with mock.patch.object(camera, "list_ports", LP([Port("/dev/cu.a", 1), Port("/dev/cu.usbmodem1", vid)])):
            self.assertEqual(camera.discover(), "/dev/cu.usbmodem1")
        with mock.patch.object(camera, "list_ports", LP([Port("/dev/cu.a", 1)])):
            with self.assertRaisesRegex(camera.CameraError, "not found"):
                camera.discover()
        with mock.patch.object(camera, "list_ports", LP([Port("/dev/cu.b", vid), Port("/dev/cu.c", vid)])):
            with self.assertRaisesRegex(camera.CameraError, "More than one"):
                camera.discover()


if __name__ == "__main__":
    unittest.main()
