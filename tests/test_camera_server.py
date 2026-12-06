"""Camera endpoints of bridge/server.py, in-process, with a simulated board. No Claude or sa3:
pipeline.accept is replaced by a stub that records what it was given."""
import http.client
import json
import sys
import threading
import time
import unittest
from unittest import mock

import _path

sys.path.insert(0, str(_path.REPO / "bridge"))
import camera  # noqa: E402
import server  # noqa: E402
from sim_board import PHOTO, SimBoard  # noqa: E402


@unittest.skipUnless(camera.serial is not None, "pyserial not installed (use .venv/bin/python)")
class CameraEndpoints(unittest.TestCase):
    def setUp(self):
        self.board = SimBoard().start()
        self.cam = camera.Camera(find=self.board.find, boot_wait=0.05, retry_s=0.1, capture_timeout=1,
                                 silence_s=0.5)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.httpd.daemon_threads = True
        self.httpd.camera = self.cam
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.cam.start()
        end = time.monotonic() + 5
        while not self.cam.connected and time.monotonic() < end:
            time.sleep(0.01)
        self.accepted = []
        patch = mock.patch.object(server.pipeline, "accept", side_effect=self._accept)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.cam.stop()
        self.board.unplug()

    def _accept(self, data, seconds=None):
        self.accepted.append((data, seconds))
        return "0123456789ab"

    def request(self, method, path, headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict(r.getheaders()), data

    def test_status(self):
        status, headers, body = self.request("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        data = json.loads(body)
        self.assertEqual(data["camera"], {"connected": True, "port": self.board.path, "error": None})
        self.assertIn(data["audio"]["ready"], (True, False))

    def test_stream_parts(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/api/camera/stream")
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Type"), "multipart/x-mixed-replace; boundary=frame")
        for _ in range(3):
            self.assertEqual(r.fp.readline(), b"--frame\r\n")
            self.assertEqual(r.fp.readline(), b"Content-Type: image/jpeg\r\n")
            length = int(r.fp.readline().split(b":")[1])
            self.assertEqual(r.fp.readline(), b"\r\n")
            jpeg = r.fp.read(length)
            self.assertEqual((jpeg[:2], jpeg[-2:]), (b"\xff\xd8", b"\xff\xd9"))
            self.assertEqual(r.fp.readline(), b"\r\n")
        c.close()

    def test_stream_ends_when_camera_goes(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/api/camera/stream")
        r = c.getresponse()
        r.fp.readline()
        self.board.unplug()
        rest = r.read()  # returns once the server ends the stream
        self.assertTrue(rest.endswith(b"--frame--\r\n"))
        c.close()

    def test_stream_does_not_resend_a_stale_frame(self):
        self.cam.silence_s = 10  # (so the bridge doesn't reconnect during the test)
        self.board.stall_preview = True  # the board stays connected but stops sending frames
        time.sleep(server.STREAM_MAX_AGE_S + 0.3)
        self.assertTrue(self.cam.connected)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=0.8)
        c.request("GET", "/api/camera/stream")
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        with self.assertRaises(TimeoutError):  # no part: the page's stall check takes over
            r.fp.readline()
        c.close()

    def test_capture_rejected_photo_gets_camera_message(self):
        with mock.patch.object(server.pipeline, "accept",
                               side_effect=server.pipeline.Rejected(422, "This photo has no camera settings "
                                                                         "(missing ExposureTime). Use a photo taken with a camera.")):
            status, _, body = self.request("POST", "/api/camera/capture")
        self.assertEqual(status, 422)
        self.assertEqual(json.loads(body)["message"], server.CAMERA_PHOTO_REJECTED)

    def test_stream_refuses_other_sites(self):
        status, _, _ = self.request("GET", "/api/camera/stream", {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

    def test_capture_starts_a_run(self):
        status, _, body = self.request("POST", "/api/camera/capture")
        self.assertEqual(status, 202, body)
        self.assertEqual(json.loads(body), {"id": "0123456789ab"})
        (data, seconds), = self.accepted
        self.assertIsNone(seconds)  # default clip length
        self.assertIn(PHOTO[2:], data)
        self.assertIn(b"Exif\x00\x00", data[:200])

    def test_capture_checks_origin(self):
        status, _, _ = self.request("POST", "/api/camera/capture", {"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/camera/capture", {"Host": "evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.board.captures, 0)

    def test_capture_busy(self):
        with mock.patch.object(server.pipeline, "is_busy", return_value=True):
            status, _, body = self.request("POST", "/api/camera/capture")
        self.assertEqual(status, 409)
        self.assertEqual(self.board.captures, 0)  # no photo taken just to be thrown away

    def test_capture_board_error(self):
        self.board.err_next_capture = "capture failed"
        status, _, body = self.request("POST", "/api/camera/capture")
        self.assertEqual(status, 502)
        self.assertIn("capture failed", json.loads(body)["message"])

    def test_capture_timeout(self):
        self.board.ignore_captures = True
        status, _, body = self.request("POST", "/api/camera/capture")
        self.assertEqual(status, 504)
        self.assertIn("message", json.loads(body))

    def test_offline(self):
        self.board.unplug()
        end = time.monotonic() + 3
        while self.cam.connected and time.monotonic() < end:
            time.sleep(0.01)
        for method, path in (("GET", "/api/camera/stream"), ("POST", "/api/camera/capture")):
            status, _, body = self.request(method, path)
            self.assertEqual(status, 503, path)
            self.assertTrue(json.loads(body)["message"])
        data = json.loads(self.request("GET", "/api/status")[2])
        self.assertFalse(data["camera"]["connected"])
        self.assertTrue(data["camera"]["error"])


if __name__ == "__main__":
    unittest.main()
