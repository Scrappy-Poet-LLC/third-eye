"""third-eye bridge: stdlib HTTP server on 127.0.0.1.

    python3 bridge/server.py          (env: PORT, CLIP_SECONDS, CLAUDE_MODEL, CLAUDE_POOL=0, SA3_DIR,
                                       SA3_WORKER=0, SA3_STEPS, NO_WARMUP=1)

Ctrl-C or SIGTERM/SIGHUP stops the server and kills its helper processes (Claude spares, the sa3 worker).

POST /api/runs            raw image bytes -> 202 {id} | 409 | 413 | 415 | 422 {message}
GET  /api/runs/{id}       run.json
GET  /runs/{id}/{file}    image.jpg | score.wav | capture.wav | express.wav  ("canned" -> demo/canned/)
GET  /, /app.js, /style.css
"""
from __future__ import annotations

import urllib.parse
import json
import os
import re
import signal
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # flat imports when run as a script

import config  # noqa: E402
import pipeline  # noqa: E402

STATIC = {  # url path -> (file in web/, content type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
RUN_FILES = {
    "image.jpg": "image/jpeg",
    "score.wav": "audio/wav",
    "capture.wav": "audio/wav",
    "express.wav": "audio/wav",
}
API_RUN = re.compile(r"^/api/runs/([^/]+)$")
RUN_FILE = re.compile(r"^/runs/([^/]+)/([^/]+)$")
RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


class Handler(BaseHTTPRequestHandler):
    server_version = "third-eye"
    sys_version = ""

    # ---------------------------------------------------------------- helpers

    def _send(self, status: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, obj: dict, headers: dict | None = None) -> None:
        h = {"Cache-Control": "no-store", **(headers or {})}
        self._send(status, json.dumps(obj).encode(), "application/json", h)

    def _error(self, status: int, message: str, headers: dict | None = None) -> None:
        self._json(status, {"message": message}, headers)

    def _not_found(self) -> None:
        self._error(404, "Not found.")

    def _file(self, path: Path, ctype: str) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            return self._not_found()
        headers = {"Cache-Control": "no-store", "Accept-Ranges": "bytes"}
        rng = self.headers.get("Range")
        m = RANGE.match(rng.strip()) if rng else None
        if m and (m.group(1) or m.group(2)):
            size = len(data)
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:  # suffix range: last N bytes
                start, end = max(0, size - int(m.group(2))), size - 1
            if start >= size or start > end:
                return self._send(416, b"", ctype, {**headers, "Content-Range": f"bytes */{size}"})
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            return self._send(206, data[start:end + 1], ctype, headers)
        self._send(200, data, ctype, headers)

    def _origin_ok(self, check_origin: bool) -> bool:
        """Block DNS rebinding (Host must be ours) and cross-site POSTs (Origin, if sent, must be ours)."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if (self.headers.get("Host") or "").lower() not in hosts:
            self._error(403, "Forbidden.")
            return False
        origin = self.headers.get("Origin")
        if check_origin and origin is not None and origin.lower() not in {f"http://{h}" for h in hosts}:
            self._error(403, "Forbidden.")
            return False
        return True

    def log_message(self, fmt: str, *args) -> None:
        pass  # quiet: polling is every 250 ms; see log_request

    def log_request(self, code="-", size="-") -> None:
        # Log writes and failures only. Paths hold run ids, never anything personal.
        if self.command != "GET" or not str(code).startswith(("2", "3")):
            pipeline.log(f"{self.command} {self.path.split('?')[0][:120]} {code}")

    # ---------------------------------------------------------------- routes

    def do_GET(self) -> None:
        if not self._origin_ok(check_origin=False):
            return
        path = self.path.split("?", 1)[0].split("#", 1)[0]  # raw, never url-decoded

        if path in STATIC:
            name, ctype = STATIC[path]
            return self._file(config.WEB_DIR / name, ctype)

        m = API_RUN.match(path)
        if m:
            body = pipeline.read_run_json(m.group(1))  # validates the id before any path join
            if body is None:
                return self._not_found()
            return self._send(200, body, "application/json", {"Cache-Control": "no-store"})

        m = RUN_FILE.match(path)
        if m:
            run_id, name = m.groups()
            d = pipeline.run_dir(run_id)  # None unless the id matches the regex
            if d is None or name not in RUN_FILES:
                return self._not_found()
            return self._file(d / name, RUN_FILES[name])

        self._not_found()

    do_HEAD = do_GET

    def do_POST(self) -> None:
        if not self._origin_ok(check_origin=True):
            self.close_connection = True  # body left unread
            return
        path = self.path.split("?", 1)[0]
        if path != "/api/runs":
            return self._not_found()
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._error(411, "Content-Length is required.", {"Connection": "close"})
        if length > config.MAX_UPLOAD:
            self.close_connection = True
            return self._error(413, f"That photo is too big (limit {config.MAX_UPLOAD // (1024 * 1024)} MB).",
                               {"Connection": "close"})
        if length <= 0:
            return self._error(415, "That file isn't a JPEG or HEIC photo.")
        data = self.rfile.read(length)
        if len(data) != length:
            self.close_connection = True
            return self._error(400, "Upload was incomplete.", {"Connection": "close"})
        seconds = None
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if "seconds" in query:
            try:
                seconds = float(query["seconds"][0])
            except ValueError:
                seconds = float("nan")
            if not config.MIN_SECONDS <= seconds <= config.MAX_SECONDS:  # also rejects nan/inf
                return self._error(400, f"seconds must be between {config.MIN_SECONDS:g} and {config.MAX_SECONDS:g}.")
        try:
            run_id = pipeline.accept(data, seconds)
        except pipeline.Rejected as e:
            return self._error(e.status, e.message)
        except Exception:
            import traceback
            traceback.print_exc()
            return self._error(500, "Couldn't start the run.")
        self._json(202, {"id": run_id})

    def do_PUT(self) -> None:
        self._error(405, "Method not allowed.", {"Allow": "GET, HEAD, POST"})

    do_DELETE = do_PATCH = do_PUT


def _exit_on_signal(signum, frame) -> None:
    raise KeyboardInterrupt  # unwinds serve_forever into main()'s cleanup


def main() -> None:
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _exit_on_signal)
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer((config.HOST, config.PORT), Handler)
    httpd.daemon_threads = True
    pipeline.log(f"serving http://{config.HOST}:{config.PORT}/  (clips {config.CLIP_SECONDS:g}s, model {config.CLAUDE_MODEL})")
    if os.environ.get("NO_WARMUP") != "1":
        pipeline.start_warmup()
        pipeline.log("warming up (uploads return 409 until ready)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        pipeline.shutdown()  # Claude spares + calls in flight, sa3 worker + CLI renders in flight
        pipeline.log("stopped")


if __name__ == "__main__":
    main()
