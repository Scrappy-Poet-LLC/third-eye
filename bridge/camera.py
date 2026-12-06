"""USB camera: the partner's XIAO ESP32S3 Sense + OV3660 running UsbCamera.ino, over USB serial.

One background thread owns the serial port (only one program can have it open). It finds the
board by its Espressif USB vendor id, opens it, waits for the board to restart, stops any
leftover preview ('s'), pings it ('p' -> "PONG ok"), starts the live preview ('v') and then
reads packets for as long as the board is there:

    FRM <len>\\n<JPEG>                                   320x240 live preview frame
    IMG <len> exp16=.. vts=.. frame_us=.. gain16=..\\n<JPEG>   1600x1200 photo, after 'c'
    ERR <reason>\\n                                       the photo failed
    PONG ok | PONG nocamera                              reply to 'p'

The latest preview frame is published to stream viewers (wait_frame). capture() sends 'c' and
waits for the IMG packet (preview frames may arrive before it), then adds EXIF with the kit's
own add_exif()/exposure_from_sensor(), with no location. Garbage lines and damaged frames are
skipped. When the board goes away the camera is marked offline and discovery is retried every
couple of seconds. On stop() the preview is stopped ('s') and the port closed.

Without pyserial the camera is simply offline, with an error saying how to install it.
Nothing here is configured by environment variables; the port is always auto-discovered
(tests pass their own `find` function).
"""
from __future__ import annotations

import re
import sys
import threading
import time
from datetime import datetime

import config
from camera_kit import capture as kit

try:
    import serial
    from serial.tools import list_ports
except ImportError:  # the bridge still runs; the camera stays offline
    serial = None
    list_ports = None

NO_PYSERIAL = ("pyserial is not installed, so the USB camera is off. Install it in the project venv "
               "(uv venv && uv pip install -r requirements.txt) and start the server with "
               ".venv/bin/python bridge/server.py.")
SOI, EOI = b"\xff\xd8", b"\xff\xd9"
HEADER_LINE = re.compile(r"(FRM|IMG) (\d+)((?: \S+)*)\s*$")
ERR_LINE = re.compile(r"ERR (.*)$")
PONG_LINE = re.compile(r"PONG(?: (\w+))?\s*$")
HEADER_IN_BODY = re.compile(rb"(?:FRM|IMG) \d+[^\n]{0,120}\n")  # a header where a body should be
PING_TIMEOUT_S = 3.0
NOMINAL_EXPOSURE_S = 1 / 30  # written when the board's readings give no shutter speed
STALE_REPLY_S = 30.0       # how long a timed-out capture's late reply is still expected
PING_TRIES = 2
MAX_SILENT = 3            # silences in a row (each `silence_s` long) before we reconnect
FRM_BODY_S, IMG_BODY_S = 5.0, 20.0


def log(msg: str) -> None:
    print(f"[third-eye] camera: {msg}", file=sys.stderr, flush=True)


class CameraError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class CameraOffline(CameraError):
    pass


class CaptureTimeout(CameraError):
    pass


class CameraBusy(CameraError):
    pass


class _Reconnect(Exception):
    """End this serial session and go back to discovery, with a reason for the status."""


def discover() -> str:
    """The port of the one Espressif board that is plugged in. Raises CameraError otherwise."""
    if list_ports is None:
        raise CameraError(NO_PYSERIAL)
    try:
        return kit.find_port(list_ports)
    except SystemExit as e:  # the kit's CLI-style exit with a message
        text = str(e.code or "")
        if text.startswith("More than one"):
            raise CameraError("More than one camera board is plugged in. Unplug the extra one.") from None
        raise CameraError("Camera not found. Is it plugged in with a data cable?") from None


def exposure(info: dict) -> tuple[float, int, bool]:
    """(seconds, iso, estimated) for a photo's EXIF, from the board's IMG readings.

    Uses the kit's exposure_from_sensor(). Where it can't tell (the firmware sends frame_us=0
    when the frame period can't be timed within 2 s, -1 for a register it couldn't read, and
    the kit rejects an exposure longer than ~1 frame), falls back to the frame period if that
    was measured sensibly (the exposure can't be much longer than one frame), else
    NOMINAL_EXPOSURE_S; and to kit.BASE_ISO. estimated is True if any fallback was used.
    """
    seconds, iso = kit.exposure_from_sensor(info)
    estimated = seconds is None or iso is None
    if seconds is None:
        frame_us = info.get("frame_us", 0)
        seconds = frame_us / 1e6 if 10_000 <= frame_us <= 2_000_000 else NOMINAL_EXPOSURE_S
    if iso is None:
        iso = kit.BASE_ISO
    return seconds, iso, estimated


# ---------------------------------------------------------------- packet parser

class PacketParser:
    """Turns the board's byte stream into packets: (kind, payload, info).

    kind is "FRM" or "IMG" (payload = JPEG bytes, info = the header's name=value ints),
    "ERR" (payload = reason text), "PONG" (payload = "ok" | "nocamera" | "") or "LOST" (an IMG
    header was seen but its photo was damaged or never finished arriving; payload = "").
    Anything else (boot messages, noise) is skipped. A body that doesn't start like a JPEG,
    that contains the next packet's header (it was cut short), or that doesn't finish arriving
    in time is dropped and the parser resyncs on the next header line.
    """

    def __init__(self, max_bytes: int = kit.MAX_IMAGE_BYTES):
        self.max_bytes = max_bytes
        self.buf = bytearray()
        self.want: tuple | None = None   # (kind, size, info, deadline) while reading a body
        self.dropped = 0                  # damaged packets skipped (for tests and logs)

    def reset(self) -> None:
        self.buf.clear()
        self.want = None

    def feed(self, data: bytes, now: float | None = None) -> list:
        now = time.monotonic() if now is None else now
        self.buf += data
        out = []
        while True:
            if self.want is not None:
                kind, size, info, deadline = self.want
                if len(self.buf) < size:
                    if now > deadline:  # the rest never came: drop it, look for the next header
                        self._lost(kind, out)
                        self._drop_body()
                        continue
                    break
                body = bytes(self.buf[:size])
                self.want = None
                if body[:2] != SOI:
                    self._lost(kind, out)  # not a JPEG: parse these bytes as lines again
                    continue
                if not body.rstrip(b"\x00").endswith(EOI):
                    m = HEADER_IN_BODY.search(body, 2)
                    if m:  # cut short: the next packet started inside it
                        self._lost(kind, out)
                        del self.buf[:m.start()]
                        continue
                del self.buf[:size]
                out.append((kind, body, info))
                continue

            nl = self.buf.find(b"\n")
            if nl < 0:
                if len(self.buf) > 4096:  # a long run of non-lines is noise; keep a tail for a header
                    del self.buf[:-256]
                break
            text = bytes(self.buf[:nl]).decode("ascii", errors="replace").strip()
            del self.buf[:nl + 1]
            m = HEADER_LINE.search(text)
            if m:
                size = int(m.group(2))
                if not 0 < size <= self.max_bytes:
                    self._lost(m.group(1), out)
                    continue
                info = {}
                for part in m.group(3).split():
                    name, _, value = part.partition("=")
                    try:
                        info[name] = int(value)
                    except ValueError:
                        pass
                limit = IMG_BODY_S if m.group(1) == "IMG" else FRM_BODY_S
                self.want = (m.group(1), size, info, now + limit)
                continue
            m = ERR_LINE.search(text)
            if m:
                out.append(("ERR", m.group(1).strip() or "unknown error", {}))
                continue
            m = PONG_LINE.search(text)
            if m:
                out.append(("PONG", m.group(1) or "", {}))
        return out

    def _lost(self, kind: str, out: list) -> None:
        self.dropped += 1
        if kind == "IMG":
            out.append(("LOST", "", {}))

    def _drop_body(self) -> None:
        self.want = None
        m = HEADER_IN_BODY.search(self.buf)
        if m:
            del self.buf[:m.start()]
        else:
            self.buf.clear()


# ---------------------------------------------------------------- the camera

class _Pending:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: tuple | None = None
        self.error: CameraError | None = None


class Camera:
    """Owns the board. start() once; status(), wait_frame() and capture() from any thread; stop()."""

    def __init__(self, find=discover, *, baud: int = config.CAMERA_BAUD,
                 boot_wait: float = config.CAMERA_BOOT_WAIT_S, retry_s: float = config.CAMERA_RETRY_S,
                 capture_timeout: float = config.CAMERA_CAPTURE_TIMEOUT_S, silence_s: float = 3.0):
        self._find = find
        self.baud = baud
        self.boot_wait = boot_wait
        self.retry_s = retry_s
        self.capture_timeout = capture_timeout
        self.silence_s = silence_s
        self._cond = threading.Condition()   # guards everything below; notified on frames and status
        self._connected = False
        self._port: str | None = None
        self._error: str | None = None if serial is not None else NO_PYSERIAL
        self._frame: bytes | None = None
        self._seq = 0
        self._pending: _Pending | None = None
        self._frame_at = 0.0                  # monotonic time the current frame arrived
        self._stale: list[float] = []         # per timed-out capture: until when its reply may still come
        self.stale_reply_s = STALE_REPLY_S
        self._ser = None
        self._stop = threading.Event()
        self._write_lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._logged_error: str | None = None
        self.frames = 0  # preview frames received (diagnostics)

    # ------------------------------------------------------------ public

    def start(self) -> None:
        if serial is None:
            log(NO_PYSERIAL)
            return
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        """Stop the preview, close the port and end the thread. Idempotent."""
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)

    def status(self) -> dict:
        with self._cond:
            return {"connected": self._connected, "port": self._port,
                    "error": None if self._connected else (self._error or "The camera is offline.")}

    @property
    def connected(self) -> bool:
        with self._cond:
            return self._connected

    def wait_frame(self, after_seq: int, timeout: float, max_age: float | None = None) -> tuple[int, bytes] | None:
        """The newest preview frame once it is newer than after_seq: (seq, jpeg).

        Returns at once if a newer frame is already there (pass -1 to get the current one), unless
        it arrived more than max_age seconds ago: then it waits for a fresh one (a stalled preview
        must not look live). None on timeout, or as soon as the camera goes offline or is stopped.
        """
        end = time.monotonic() + timeout

        def ready() -> bool:
            return (self._frame is not None and self._seq != after_seq
                    and (max_age is None or time.monotonic() - self._frame_at <= max_age))

        with self._cond:
            while self._connected and not self._stop.is_set() and not ready():
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)
            if self._connected and ready():
                return self._seq, self._frame
            return None

    def capture(self) -> tuple[bytes, dict]:
        """Take a full-resolution photo. Returns (JPEG with EXIF, info).

        info holds the board's sensor readings plus "seconds" and "iso" as estimated by the kit,
        and "estimated" (True if either was missing and a fallback was written instead: the
        frame period, else NOMINAL_EXPOSURE_S, and kit.BASE_ISO), so the photo always carries
        the settings a run needs. No location is written. Raises CameraOffline, CameraBusy,
        CaptureTimeout or CameraError (the board's ERR reason).
        """
        if not self._capture_lock.acquire(blocking=False):
            raise CameraBusy("Already taking a photo.")
        try:
            pending = _Pending()
            with self._cond:
                if not self._connected:
                    raise CameraOffline(self._error or "The camera is offline.")
                self._pending = pending
            try:
                self._write(b"c")
            except Exception:
                raise CameraOffline("The camera was disconnected.") from None
            if not pending.event.wait(self.capture_timeout):
                with self._cond:
                    if not pending.event.is_set():  # (else the reply landed just now: use it)
                        # The board still owes a reply to this 'c'. When it comes late it must not
                        # be taken as the reply to the next capture.
                        self._stale.append(time.monotonic() + self.stale_reply_s)
                        self._pending = None
                        raise CaptureTimeout(f"The camera didn't send the photo within "
                                             f"{self.capture_timeout:g} s. Try again.")
            if pending.error is not None:
                raise pending.error
            jpeg, info = pending.result
        finally:
            with self._cond:
                self._pending = None
            self._capture_lock.release()
        seconds, iso, estimated = exposure(info)
        if estimated:
            log(f"the board's exposure readings were incomplete ({info}); "
                f"wrote {kit.describe_exposure(seconds, iso)} instead")
        jpeg = kit.add_exif(jpeg, datetime.now(), None, None, seconds, iso)  # no location, ever
        return jpeg, {**info, "seconds": seconds, "iso": iso, "estimated": estimated}

    # ------------------------------------------------------------ internals

    def _set_status(self, connected: bool, port: str | None, error: str | None) -> None:
        with self._cond:
            self._connected, self._port, self._error = connected, port, error
            if not connected:
                self._frame = None
            self._cond.notify_all()
        if connected:
            self._logged_error = None
            log(f"connected on {port}, live preview on")
        elif error and error != self._logged_error:
            self._logged_error = error
            log(error)

    def _write(self, data: bytes) -> None:
        with self._write_lock:
            ser = self._ser
            if ser is None:
                raise CameraOffline("The camera is offline.")
            ser.write(data)
            ser.flush()

    def _finish_pending(self, result: tuple | None = None, error: CameraError | None = None) -> bool:
        with self._cond:
            p = self._pending
            if p is None or p.event.is_set():
                return False
            p.result, p.error = result, error
            p.event.set()
            return True

    def _reply(self, kind: str, payload, info: dict) -> None:
        """The board's one reply to a 'c': IMG, ERR or LOST (the photo arrived damaged)."""
        with self._cond:
            now = time.monotonic()
            self._stale = [t for t in self._stale if t > now]
            if self._stale:  # owed to a capture that already timed out: not this one's
                self._stale.pop(0)
                log(f"dropped a late {kind} reply to a capture that had timed out")
                return
        if kind == "IMG":
            done = self._finish_pending(result=(payload, info))
        elif kind == "ERR":
            done = self._finish_pending(error=CameraError(f"The camera couldn't take the photo: {payload}."))
        else:
            done = self._finish_pending(error=CameraError("The photo arrived damaged. Try again."))
        if not done:
            log(f"ignored a {kind} reply nobody asked for" + (f": {payload}" if kind == "ERR" else ""))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                port = self._find()
            except CameraError as e:
                self._set_status(False, None, e.message)
                self._stop.wait(self.retry_s)
                continue
            except Exception as e:
                self._set_status(False, None, f"Camera discovery failed: {e}")
                self._stop.wait(self.retry_s)
                continue
            if not port:
                self._set_status(False, None, "Camera not found. Is it plugged in with a data cable?")
                self._stop.wait(self.retry_s)
                continue
            try:
                ser = serial.Serial(port, self.baud, timeout=0.1, write_timeout=2, exclusive=True)
            except (serial.SerialException, OSError, ValueError) as e:
                self._set_status(False, None, f"Couldn't open the camera on {port}: {e}. "
                                              "Close the Arduino Serial Monitor or any other camera program.")
                self._stop.wait(self.retry_s)
                continue
            reason = "The camera was disconnected."
            try:
                with self._write_lock:
                    self._ser = ser
                self._session(ser, port)
            except _Reconnect as e:
                reason = str(e)
            except (serial.SerialException, OSError) as e:
                reason = f"The camera was disconnected ({str(e)[:120]})."
            except Exception as e:  # never let the thread die
                reason = f"Camera error: {e}"
            finally:
                if self._stop.is_set():
                    try:
                        ser.write(b"s")  # leave the board idle
                        ser.flush()
                    except Exception:
                        pass
                with self._write_lock:
                    self._ser = None
                try:
                    ser.close()
                except Exception:
                    pass
                self._finish_pending(error=CameraOffline("The camera was disconnected while taking the photo."))
            if self._stop.is_set():
                self._set_status(False, None, "The camera is stopped.")
                return
            self._set_status(False, None, reason)
            self._stop.wait(self.retry_s)

    def _session(self, ser, port: str) -> None:
        """Talk to one opened board until it goes away (raises) or stop() is called (returns)."""
        self._set_status(False, port, f"Connecting to the camera on {port}...")
        if self._stop.wait(self.boot_wait):  # the board may restart when the port opens
            return
        self._write(b"s")                    # stop any preview left running by an earlier session
        if self._stop.wait(0.3):
            return
        ser.reset_input_buffer()
        parser = PacketParser()
        with self._cond:
            self._stale.clear()

        live = False
        tries = 0
        self._write(b"p")
        ping_deadline = time.monotonic() + PING_TIMEOUT_S
        last_packet = time.monotonic()
        silent = 0

        while not self._stop.is_set():
            waiting = ser.in_waiting
            chunk = ser.read(min(max(1, waiting), 65536))
            now = time.monotonic()
            for kind, payload, info in parser.feed(chunk, now):
                last_packet, silent = now, 0
                if kind == "PONG" and not live:
                    if payload == "nocamera":
                        raise _Reconnect("The camera board answered, but its camera did not start. Reseat the "
                                         "ribbon cable (and check PSRAM is set to OPI PSRAM), then replug it.")
                    self._write(b"v")
                    live = True
                    self._set_status(True, port, None)
                elif kind == "FRM" and live:
                    self.frames += 1
                    with self._cond:
                        self._frame = payload
                        self._frame_at = now
                        self._seq += 1
                        self._cond.notify_all()
                elif kind in ("IMG", "ERR", "LOST"):
                    self._reply(kind, payload, info)

            if not live:
                if now > ping_deadline:
                    tries += 1
                    if tries >= PING_TRIES:
                        raise _Reconnect("The camera board is not answering. Check UsbCamera.ino is uploaded, "
                                         "then press the board's RESET button.")
                    self._write(b"p")
                    ping_deadline = now + PING_TIMEOUT_S
                continue

            with self._cond:
                capturing = self._pending is not None
            if capturing:
                last_packet = max(last_packet, now - self.silence_s / 2)  # the board pauses the preview for a photo
            elif now - last_packet > self.silence_s:
                silent += 1
                if silent >= MAX_SILENT:
                    raise _Reconnect("The camera stopped sending; reconnecting.")
                self._write(b"v")  # the firmware stops previewing if a frame stalls; restart it
                last_packet = now
