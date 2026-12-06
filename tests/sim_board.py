"""A simulated UsbCamera.ino board on a pseudo-terminal, for tests (no hardware).

    board = SimBoard(); board.start()
    cam = camera.Camera(find=board.find, boot_wait=0.05, retry_s=0.1)

It speaks the firmware's protocol over the pty's master side: 'p' -> "PONG ok" (or
"PONG nocamera"), 'v'/'s' start/stop the 320x240 preview (one "FRM <len>\\n" + JPEG every
`frame_interval`), 'c' -> "IMG <len> exp16=.. vts=.. frame_us=.. gain16=..\\n" + JPEG, or
"ERR <reason>". Like the firmware it stops previewing when nobody reads a frame for 1 s.
Faults: inject_garbage(), damage_next_frame(), err_next_capture, ignore_captures, photo_info,
stall_preview, capture_delay (longer than the bridge's timeout = a late reply),
unplug() (closes the pty) and plug() (a fresh pty, as on a replug).
"""
from __future__ import annotations

import os
import select
import threading
import time
import tty
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "camera"
PREVIEW_FRAMES = [(FIXTURES / f"preview-{i}.jpg").read_bytes() for i in range(8)]
PHOTO = (FIXTURES / "photo.jpg").read_bytes()
# exp16=8000 -> 500 lines of vts=1000 at 66 666 us/frame = 1/30 s; gain16=32 -> ISO 200
PHOTO_INFO = "exp16=8000 vts=1000 frame_us=66666 gain16=32"


class SimBoard:
    def __init__(self, frame_interval: float = 0.03, camera_ok: bool = True, boot_noise: bool = True,
                 capture_delay: float = 0.3, frames_before_img: int = 2):
        self.frames_before_img = frames_before_img  # preview frames sent between 'c' and the IMG packet
        self.frame_interval = frame_interval
        self.camera_ok = camera_ok
        self.boot_noise = boot_noise
        self.capture_delay = capture_delay
        self.err_next_capture: str | None = None
        self.ignore_captures = False
        self.photo_info = PHOTO_INFO   # the IMG header's sensor readings
        self.tag_captures = False      # add "n=<capture number>" to IMG headers (not in the firmware)
        self.stall_preview = False     # stay connected but send no preview frames (fb_get keeps failing)
        self.commands: list[str] = []
        self.frames_sent = 0
        self.captures = 0
        self.path: str | None = None
        self._lock = threading.Lock()
        self._inject: list[bytes] = []
        self._damage_next = False
        self._master = self._slave = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    # ------------------------------------------------------------ control

    def start(self) -> "SimBoard":
        self.plug()
        return self

    def find(self) -> str | None:
        """Stands in for camera.discover(): the pty path while plugged in."""
        return self.path

    def plug(self) -> None:
        self.unplug()
        master, slave = os.openpty()
        tty.setraw(slave)  # no echo or line editing before the bridge opens it (it sets raw too)
        self._master, self._slave = master, slave  # the slave fd is held so the pty stays usable
        self.path = os.ttyname(slave)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(master, self._stop), name="sim-board",
                                        daemon=True)
        self._thread.start()

    def unplug(self) -> None:
        """Like pulling the cable: the port disappears and the bridge's reads fail."""
        self.path = None
        if self._thread is not None:
            self._stop.set()
            self._thread.join(2)
            self._thread = None
        for fd in (self._master, self._slave):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._master = self._slave = None

    stop = unplug

    def inject_garbage(self, data: bytes = b"\x00\x17garbage line \xff\xfe\r\nE (1234) cam_hal: EV-EOF-OVF\r\nFRM notanumber\n") -> None:
        with self._lock:
            self._inject.append(data)

    def damage_next_frame(self) -> None:
        """The next preview frame is announced with its size but cut short."""
        with self._lock:
            self._damage_next = True

    # ------------------------------------------------------------ the "firmware"

    def _send(self, fd: int, data: bytes, stall_s: float) -> bool:
        sent, last = 0, time.monotonic()
        while sent < len(data):
            _, w, _ = select.select([], [fd], [], 0.05)
            if w:
                try:
                    n = os.write(fd, data[sent:sent + 1024])
                except BlockingIOError:
                    n = 0
                except OSError:
                    return False
                if n:
                    sent += n
                    last = time.monotonic()
                    continue
            if time.monotonic() - last > stall_s:
                return False
        return True

    def _run(self, fd: int, stop: threading.Event) -> None:
        os.set_blocking(fd, False)
        previewing = False
        next_frame = time.monotonic()
        i = 0
        try:
            if self.boot_noise:
                self._send(fd, b"ESP-ROM:esp32s3-20210327\r\nbuild: Mar 27 2021\r\nrst:0x15 (USB_UART_CHIP_RESET)\r\n", 1)
            while not stop.is_set():
                with self._lock:
                    inject, self._inject = self._inject, []
                for chunk in inject:
                    self._send(fd, chunk, 1)
                r, _, _ = select.select([fd], [], [], 0.005)
                if r:
                    try:
                        cmds = os.read(fd, 64)
                    except (BlockingIOError, InterruptedError):
                        cmds = b""
                    except OSError:
                        return
                    for c in cmds.decode("ascii", "replace"):
                        self.commands.append(c)
                        if c == "p":
                            self._send(fd, b"PONG ok\r\n" if self.camera_ok else b"PONG nocamera\r\n", 1)
                        elif c == "v" and self.camera_ok:
                            previewing = True
                        elif c == "s":
                            previewing = False
                        elif c == "c":
                            self._capture(fd, stop)
                if previewing and not self.stall_preview and time.monotonic() >= next_frame:
                    frame = PREVIEW_FRAMES[i % len(PREVIEW_FRAMES)]
                    i += 1
                    with self._lock:
                        damage, self._damage_next = self._damage_next, False
                    payload = frame[: len(frame) // 2] if damage else frame
                    ok = self._send(fd, b"FRM %d\n" % len(frame) + payload, 1.0)
                    if not ok:
                        previewing = False  # nobody listening: the firmware stops streaming
                    else:
                        self.frames_sent += 1
                    next_frame = time.monotonic() + self.frame_interval
        except Exception:
            pass

    def _capture(self, fd: int, stop: threading.Event) -> None:
        self.captures += 1
        if self.ignore_captures:
            return
        if not self.camera_ok:
            self._send(fd, b"ERR camera did not start - check the ribbon cable and the PSRAM setting\r\n", 1)
            return
        if stop.wait(self.capture_delay):  # resolution switch, settling frames, VSYNC timing
            return  # unplugged meanwhile
        if self.err_next_capture:
            reason, self.err_next_capture = self.err_next_capture, None
            self._send(fd, f"ERR {reason}\r\n".encode(), 1)
            return
        for k in range(self.frames_before_img):
            frame = PREVIEW_FRAMES[k % len(PREVIEW_FRAMES)]
            self._send(fd, b"FRM %d\n" % len(frame) + frame, 1)
        tag = f" n={self.captures}" if self.tag_captures else ""
        self._send(fd, f"IMG {len(PHOTO)} {self.photo_info}{tag}\n".encode() + PHOTO, 5)
