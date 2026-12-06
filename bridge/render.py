"""Render one clip with the local Stable Audio 3 (MLX) models.

Fast path: a persistent worker process (bridge/sa3_worker.py, run with the sa3 venv's python)
that keeps T5Gemma, the DiT and the decoder loaded, so a clip costs only encode + sample + decode.
warmup() starts it; requests go over stdin/stdout JSON lines. For the same prompt, seconds and
seed its WAV is byte-identical to the CLI's.

Fallback: the `sa3` wrapper CLI, exactly as before: an argument list (never a shell), stdin from
/dev/null and all three model flags. It is used transparently whenever the worker is unavailable
(not started yet, failed to start, crashed, or replied with an error), and a lost worker is
restarted in the background (at most MAX_RESTARTS per RESTART_WINDOW_S). A worker that times out
is killed and that render fails: the CLI would not be faster under whatever stalled it.

Success means the output WAV exists with more than zero frames (and, for the CLI, exit 0).

Environment: SA3_WORKER=0 disables the worker (CLI only). SA3_STEPS overrides the sampling steps
(unset = sa3's default of 8; fewer is faster but is a quality trade-off).
"""
from __future__ import annotations

import atexit
import collections
import itertools
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

try:
    from . import config
except ImportError:  # run as a plain script / module outside the package
    import config  # type: ignore[no-redef]

WORKER_SCRIPT = Path(__file__).resolve().parent / "sa3_worker.py"
WORKER_START_TIMEOUT_S = 120   # cold model load from disk; warm it is about 1 s
WORKER_WAIT_READY_S = 10       # a render that arrives while the worker loads waits this long for it
MIN_CLI_BUDGET_S = 5           # don't start a CLI fallback with less time than this left
MAX_RESTARTS = 3               # per RESTART_WINDOW_S; after that, stay on the CLI
RESTART_WINDOW_S = 300


class RenderError(RuntimeError):
    """A clip failed to render. The message is short and human-readable."""


def _tail(text: str | bytes | None, lines: int = 3, chars: int = 400) -> str:
    if not text:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    tail = "\n".join(text.strip().splitlines()[-lines:])
    return tail[-chars:]


def _frames(path: Path) -> int:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes()
    except (OSError, EOFError, wave.Error):
        return 0


def _log(msg: str) -> None:
    print(f"[third-eye] render: {msg}", file=sys.stderr, flush=True)


def _env_steps() -> int | None:
    raw = os.environ.get("SA3_STEPS", "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        return None
    return n if 1 <= n <= 32 else None


# ---------------------------------------------------------------- persistent worker

class _WorkerDead(Exception):
    """The worker is gone or unusable; the caller falls back to the CLI."""


class _Worker:
    """One sa3_worker.py process. Not thread-safe by itself: _Manager serialises requests."""

    def __init__(self) -> None:
        python = config.SA3_DIR / ".venv" / "bin" / "python"
        argv = [str(python), "-I", str(WORKER_SCRIPT), "--sa3-dir", str(config.SA3_DIR)]
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(config.SA3_DIR),
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self.replies: queue.Queue = queue.Queue()
        self.stderr_tail: collections.deque = collections.deque(maxlen=20)
        self.ids = itertools.count(1)
        threading.Thread(target=self._read_stdout, name="sa3-worker-out", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="sa3-worker-err", daemon=True).start()

    def _read_stdout(self) -> None:
        try:
            for line in self.proc.stdout:
                try:
                    self.replies.put(json.loads(line))
                except ValueError:
                    self.stderr_tail.append(f"bad protocol line: {line[:200]!r}")
        except (OSError, ValueError):
            pass
        finally:
            self.proc.stdout.close()
        self.replies.put(None)  # EOF: the worker exited

    def _read_stderr(self) -> None:  # drained so a chatty worker can never block on a full pipe
        try:
            for line in self.proc.stderr:
                self.stderr_tail.append(line.rstrip())
        except (OSError, ValueError):
            pass
        finally:
            self.proc.stderr.close()

    def alive(self) -> bool:
        return self.proc.poll() is None

    def detail(self) -> str:
        return " | ".join(list(self.stderr_tail)[-3:])[-400:]

    def wait_ready(self, timeout: float) -> dict:
        try:
            msg = self.replies.get(timeout=timeout)
        except queue.Empty:
            raise _WorkerDead(f"not ready after {timeout:g}s") from None
        if msg is None:
            raise _WorkerDead(f"exited during start-up (code {self.proc.poll()}): {self.detail()}")
        if not msg.get("ready"):
            raise _WorkerDead(f"failed to start: {msg.get('error') or self.detail()}")
        return msg

    def request(self, payload: dict, timeout: float) -> dict:
        rid = next(self.ids)
        try:
            self.proc.stdin.write(json.dumps({**payload, "id": rid}) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise _WorkerDead(f"could not write to the worker: {e}") from None
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                msg = self.replies.get(timeout=left)
            except queue.Empty:
                raise TimeoutError from None
            if msg is None:
                raise _WorkerDead(f"worker exited (code {self.proc.poll()}): {self.detail()}")
            if msg.get("id") == rid:
                return msg

    def kill(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        if self.alive():
            self.proc.kill()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


class _Manager:
    """Owns at most one worker: starts and restarts it, and serialises requests to it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()       # guards worker / starting / restarts
        self.req_lock = threading.Lock()   # one request in flight at a time
        self.worker: _Worker | None = None
        self.ready = threading.Event()     # set while self.worker is loaded and usable
        self.starting = False
        self.closed = False                # stop() was called (server exit): no restarts, no CLI
        self.wanted = False                # start() was called: keep a worker around from now on
        self.restarts: collections.deque = collections.deque()
        self.enabled = os.environ.get("SA3_WORKER", "1").strip() != "0"

    def start(self, wait: bool) -> bool:
        """Start a worker unless one is ready or starting. With wait, block until it is ready."""
        if not self.enabled:
            return False
        with self.lock:
            if self.closed:
                return False
            self.wanted = True
            launch = not self.starting and not self.ready.is_set()
            if launch:
                self.starting = True
        if launch:
            threading.Thread(target=self._launch, name="sa3-worker-start", daemon=True).start()
        if wait:
            # _launch always clears `starting`; poll so a failed start doesn't block for the full timeout
            deadline = time.monotonic() + WORKER_START_TIMEOUT_S + 5
            while not self.ready.wait(0.1) and time.monotonic() < deadline:
                with self.lock:
                    if not self.starting:
                        break
        return self.ready.is_set()

    def _launch(self) -> None:
        w = None
        try:
            t = time.monotonic()
            w = _Worker()
            info = w.wait_ready(WORKER_START_TIMEOUT_S)
            with self.lock:
                if self.closed:  # stop() ran while it loaded
                    raise _WorkerDead("stopped")
                self.worker = w
                self.ready.set()
            _log(f"worker ready (pid {w.proc.pid}, models loaded in {info.get('load_s')}s, "
                 f"{time.monotonic() - t:.1f}s from spawn)")
        except Exception as e:
            _log(f"worker unavailable, using the sa3 CLI: {e}")
            if w is not None:
                w.kill()
        finally:
            with self.lock:
                self.starting = False

    def _restart_later(self, why: str) -> None:
        now = time.monotonic()
        with self.lock:
            if self.closed:
                return
            while self.restarts and now - self.restarts[0] > RESTART_WINDOW_S:
                self.restarts.popleft()
            if len(self.restarts) >= MAX_RESTARTS:
                _log(f"worker lost ({why}); restart limit reached, staying on the sa3 CLI")
                return
            self.restarts.append(now)
        _log(f"worker lost ({why}); restarting it in the background, sa3 CLI meanwhile")
        self.start(wait=False)

    def _drop(self, w: _Worker) -> None:
        with self.lock:
            if self.worker is w:
                self.worker = None
                self.ready.clear()
        w.kill()

    def render(self, payload: dict, timeout: float) -> dict:
        """Render via the worker. Raises _WorkerDead (caller falls back to the CLI) or RenderError."""
        if not self.enabled:
            raise _WorkerDead("disabled")
        if self.closed:
            raise RenderError("shutting down")
        if not self.ready.is_set():
            with self.lock:
                starting, wanted = self.starting, self.wanted
            if not starting:
                if wanted:  # an earlier start failed or the worker was lost: try again, rate-limited
                    self._restart_later("not running")
                raise _WorkerDead("not running")
            self.ready.wait(min(WORKER_WAIT_READY_S, timeout / 2))  # a load takes ~1 s; a CLI clip ~3 s
        with self.req_lock:
            with self.lock:
                w = self.worker if self.ready.is_set() else None
            if w is None:
                raise _WorkerDead("not running")
            if not w.alive():
                self._drop(w)
                self._restart_later(f"exited while idle (code {w.proc.poll()})")
                raise _WorkerDead("not running")
            try:
                msg = w.request(payload, timeout)
            except TimeoutError:
                self._drop(w)
                self._restart_later("timed out")
                raise RenderError(f"sa3 timed out after {timeout:g}s") from None
            except _WorkerDead as e:
                self._drop(w)
                self._restart_later(str(e)[:200])
                raise
        if not msg.get("ok"):
            raise _WorkerDead(f"worker error: {msg.get('error')}")
        return msg

    def stats(self) -> dict | None:
        """Worker pid and MLX memory counters, for diagnostics."""
        with self.req_lock:
            with self.lock:
                w = self.worker if self.ready.is_set() else None
            if w is None or not w.alive():
                return None
            try:
                msg = w.request({"op": "stats"}, 5)
            except (TimeoutError, _WorkerDead):
                return None
        return {"pid": w.proc.pid, **(msg.get("mem") or {})}

    def stop(self) -> None:
        """Kill the worker and any CLI render in flight; nothing is restarted afterwards."""
        with self.lock:
            self.closed = True
            w, self.worker = self.worker, None
            self.ready.clear()
        if w is not None:
            w.kill()
        with _CLI_LOCK:
            procs = list(_CLI_PROCS)
        for proc in procs:
            if proc.poll() is None:
                proc.kill()


_CLI_PROCS: set = set()  # sa3 CLI renders in flight, killed by stop()
_CLI_LOCK = threading.Lock()
_MANAGER = _Manager()
atexit.register(_MANAGER.stop)


def start_worker(wait: bool = True) -> bool:
    """Start the persistent worker (idempotent). Returns True once it is ready."""
    return _MANAGER.start(wait=wait)


def stop_worker() -> None:
    _MANAGER.stop()


def worker_stats() -> dict | None:
    return _MANAGER.stats()


def worker_ready() -> bool:
    """True while the persistent worker is loaded (or always, if SA3_WORKER=0 chose the CLI)."""
    return _MANAGER.ready.is_set() or not _MANAGER.enabled


# ---------------------------------------------------------------- CLI path

def _render_cli(prompt: str, seconds: float, seed: int, out: Path, timeout: float, steps: int | None) -> dict:
    argv = [
        str(config.SA3_BIN),
        "--prompt", prompt,
        "--dit", "medium",
        "--decoder", "same-l",
        "--seconds", f"{seconds:g}",
        "--seed", str(seed),
        "--out", str(out),
    ]
    if steps is not None:
        argv += ["--steps", str(steps)]
    if _MANAGER.closed:
        raise RenderError("shutting down")
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise RenderError(f"could not start sa3 ({config.SA3_BIN}): {e.strerror or e}") from None
    with _CLI_LOCK:
        _CLI_PROCS.add(proc)
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, stderr = proc.communicate()
            raise RenderError(
                f"sa3 timed out after {timeout:g}s" + (f": {_tail(stderr)}" if stderr else "")
            ) from None
    finally:
        with _CLI_LOCK:
            _CLI_PROCS.discard(proc)
    p = subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    wall = time.monotonic() - t0

    if p.returncode != 0:
        detail = _tail(p.stderr) or _tail(p.stdout) or "no output"
        raise RenderError(f"sa3 exited with code {p.returncode}: {detail}")
    if not out.exists():
        raise RenderError(f"sa3 exited 0 but wrote no file: {_tail(p.stderr) or _tail(p.stdout) or 'no output'}")
    return {"seconds_wall": round(wall, 3), "via": "cli"}


# ---------------------------------------------------------------- public API

def render_clip(prompt: str, seconds: float, seed: int, out: Path, timeout: float = 30,
                steps: int | None = None) -> dict:
    """Render `prompt` to `out` (WAV). Returns {'seconds_wall': float, 'via': 'worker'|'cli', ...}.

    `steps` None means SA3_STEPS if set, else sa3's default (8).
    """
    out = Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    # A stale file must never be mistaken for this render's output.
    out.unlink(missing_ok=True)
    if steps is None:
        steps = _env_steps()

    t0 = time.monotonic()
    payload = {"prompt": prompt, "seconds": float(seconds), "seed": int(seed), "out": str(out)}
    if steps is not None:
        payload["steps"] = int(steps)
    try:
        msg = _MANAGER.render(payload, timeout)
        result = {"seconds_wall": round(time.monotonic() - t0, 3), "via": "worker",
                  "stages": msg.get("stages")}
    except _WorkerDead as e:
        if _MANAGER.closed:
            raise RenderError("shutting down") from None
        if str(e) not in ("not running", "disabled"):
            _log(f"falling back to the sa3 CLI: {e}")
        out.unlink(missing_ok=True)
        left = timeout - (time.monotonic() - t0)
        if left < MIN_CLI_BUDGET_S:
            raise RenderError(f"sa3 worker failed and too little time is left for the CLI: {str(e)[:200]}") from None
        result = _render_cli(prompt, seconds, seed, out, left, steps)

    if not out.exists():
        raise RenderError(f"sa3 wrote no file ({out.name})")
    if _frames(out) <= 0:
        raise RenderError(f"sa3 wrote an empty or unreadable WAV ({out.name}, seconds={seconds:g})")
    return result


def warmup() -> dict:
    """Start the persistent worker, then render a throwaway clip so the first real render is warm.

    Falls back to a CLI render (as before) if the worker cannot start.
    """
    t = time.monotonic()
    ready = start_worker(wait=True)
    with tempfile.TemporaryDirectory(prefix="third-eye-warmup-") as d:
        r = render_clip("ambient pad, soft, warm", 2, 1, Path(d) / "warmup.wav", timeout=120)
    r["worker"] = ready
    r["warmup_s"] = round(time.monotonic() - t, 3)
    return r


if __name__ == "__main__":  # manual smoke test: python3 bridge/render.py OUT.wav
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir()) / "render-smoke.wav"
    print(warmup())
    print(render_clip("ambient pad, soft, warm", 3, int.from_bytes(os.urandom(3), "big"), target))
