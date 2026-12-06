"""Image + descriptors -> one SA3 prompt per mode, via isolated `claude -p` calls (one per mode).

Isolation: no tools, no user/project settings, no MCP, no saved session. The image is sent
inline as base64, so Claude never needs filesystem access. Image text is untrusted input.

Latency: each mode's system prompt is static (clip length and BPM travel in the user message),
so a process can be spawned before the photo arrives. `start_pool()` keeps one pre-spawned
`claude -p` per mode waiting on stdin; a call writes its one message to a spare, closes stdin
and reads the stream, which skips the CLI's start-up (~0.5 s per call, measured). Each process
still serves exactly one message and is then discarded, so isolation is unchanged. Without a
pool, calls spawn cold as before.
"""
from __future__ import annotations

import atexit
import base64
import functools
import json
import queue
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent / "prompts"  # base.md + <mode>.md
PREFIX = {
    "capture": "TrackType: SFX",
    "score": "TrackType: Music, VocalType: Instrumental",
    "express": "TrackType: Music, VocalType: Instrumental",
}
FORBIDDEN = [
    (re.compile(r"\bloop(s|ing|ed)?\b", re.I), "uses the word loop"),
    (re.compile(r"https?://|www\.", re.I), "contains a URL"),
    (re.compile(r"(^|\s)(~/[\w.-]|/[\w.-]+/)"), "contains a file path"),
    (re.compile(r"-----BEGIN|\bgh[pousr]_\w{10,}|\bAKIA[0-9A-Z]{12,}|\bsk-[\w-]{10,}"), "contains a secret-like token"),
]
MIN_WORDS, MAX_WORDS = 30, 140  # spec: aim 40-70, accept 30-140
SPARE_MAX_AGE_S = 600.0  # spares older than this are replaced (fresh auth/connection state)

_LIVE: set = set()  # every pooled-path process (spare or in flight), so shutdown() can kill them all
_LIVE_LOCK = threading.Lock()
_CLOSED = threading.Event()  # set by shutdown(): no new calls, nothing respawned


class ClaudeStepError(RuntimeError):
    pass


def _argv(system_prompt: str, model: str) -> list[str]:
    return [
        "claude", "-p",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--include-partial-messages",  # text deltas, so a pooled call can return on the closing brace
        "--tools", "", "--setting-sources", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--no-session-persistence", "--disable-slash-commands",
        "--model", model,
        "--system-prompt", system_prompt,
    ]


def _user_line(content: list[dict]) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def _result_or_raise(result: dict | None, returncode: int | None, stderr: str) -> tuple[str, dict]:
    if result is None or result.get("is_error") or (returncode not in (0, None)):
        detail = (result or {}).get("result") or stderr.strip()[-300:] or f"exit {returncode}"
        raise ClaudeStepError(f"Claude call failed: {detail}")
    meta = {"duration_ms": result.get("duration_ms"), "cost_usd": result.get("total_cost_usd")}
    return result.get("result") or "", meta


def _complete_object(text: str) -> bool:
    """True once the streamed text holds a whole JSON object (the reply format is JSON only)."""
    if "}" not in text:
        return False
    try:
        return isinstance(parse(text), dict)
    except (ValueError, json.JSONDecodeError):
        return False


# ---------------------------------------------------------------- one CLI process

class _Proc:
    """One isolated `claude -p` process in an empty temp cwd, waiting for its single message."""

    def __init__(self, argv: list[str]):
        if _CLOSED.is_set():
            raise ClaudeStepError("Claude step is shutting down")
        self.key = tuple(argv)
        self.born = time.monotonic()
        self._cwd = tempfile.TemporaryDirectory(prefix="third-eye-claude-")  # no project CLAUDE.md
        self._err = tempfile.TemporaryFile(mode="w+")
        try:
            self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err,
                                      text=True, cwd=self._cwd.name)
        except BaseException:
            self._err.close()
            self._cwd.cleanup()
            raise
        with _LIVE_LOCK:
            _LIVE.add(self)

    def alive(self) -> bool:
        return self.p.poll() is None

    def close(self) -> None:
        with _LIVE_LOCK:
            _LIVE.discard(self)
        if self.p.poll() is None:
            self.p.kill()
        try:
            self.p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        for f in (self.p.stdin, self.p.stdout):
            try:
                if f:
                    f.close()
            except OSError:
                pass
        self._err.close()
        self._cwd.cleanup()

    def _stderr(self) -> str:
        try:
            self._err.seek(0)
            return self._err.read()
        except (OSError, ValueError):
            return ""

    def run(self, content: list[dict], timeout: float, stop_early: bool) -> tuple[str, dict]:
        """Send the message, close stdin, read the stream. Always closes the process."""
        t0 = time.monotonic()
        lines: queue.Queue = queue.Queue()

        def reader() -> None:
            try:
                for line in self.p.stdout:
                    lines.put(line)
            except (OSError, ValueError):
                pass
            lines.put(None)

        try:
            try:
                self.p.stdin.write(_user_line(content))
                self.p.stdin.close()
            except (BrokenPipeError, OSError) as e:
                raise ClaudeStepError(f"Claude call failed: process gone ({e}) {self._stderr().strip()[-200:]}")
            threading.Thread(target=reader, name="claude-stream", daemon=True).start()
            result, text = None, ""
            while True:
                left = timeout - (time.monotonic() - t0)
                if left <= 0:
                    raise ClaudeStepError(f"Claude timed out after {timeout:.0f}s")
                try:
                    line = lines.get(timeout=left)
                except queue.Empty:
                    continue
                if line is None:
                    break
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ty = ev.get("type")
                if ty == "result":
                    result = ev
                    break
                if stop_early and ty == "stream_event":
                    delta = (ev.get("event") or {}).get("delta") or {}
                    if delta.get("type") == "text_delta":
                        text += delta.get("text", "")
                        if _complete_object(text):  # the reply is complete; skip the ~50 ms tail
                            return text, {"duration_ms": round((time.monotonic() - t0) * 1000), "cost_usd": None,
                                          "early": True}
            if result is None:
                try:
                    self.p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
            return _result_or_raise(result, self.p.poll() if result is None else 0, self._stderr())
        finally:
            self.close()


# ---------------------------------------------------------------- spare pool

class Pool:
    """Pre-spawned spares, at most one per argv. A spare is used once, then replaced.

    prewarm(argvs) registers the argvs to keep warm and spawns them. acquire(argv) hands over a
    live spare with exactly that argv (or None). replenish(argv) spawns a replacement. A
    maintenance thread replaces dead spares and ones older than max_age_s. close() kills them all.
    """

    def __init__(self, max_age_s: float = SPARE_MAX_AGE_S, check_every_s: float = 15.0):
        self.max_age_s = max_age_s
        self.check_every_s = check_every_s
        self._lock = threading.Lock()
        self._keys: set[tuple] = set()
        self._spares: dict[tuple, _Proc] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def prewarm(self, argvs: list[list[str]]) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            self._keys.update(tuple(a) for a in argvs)
            if self._thread is None:
                self._thread = threading.Thread(target=self._maintain, name="claude-pool", daemon=True)
                self._thread.start()
        for a in argvs:
            self.replenish(a)

    def acquire(self, argv: list[str]) -> _Proc | None:
        with self._lock:
            proc = self._spares.pop(tuple(argv), None)
        if proc is not None and not (proc.alive() and time.monotonic() - proc.born < self.max_age_s):
            proc.close()
            return None
        return proc

    def replenish(self, argv: list[str]) -> None:
        key = tuple(argv)
        with self._lock:
            if self._stop.is_set() or key not in self._keys or key in self._spares:
                return
            try:
                self._spares[key] = _Proc(list(key))
            except ClaudeStepError:
                return
            except OSError as e:
                print(f"[third-eye] claude pool: spawn failed: {e}", flush=True)

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            spares, self._spares = list(self._spares.values()), {}
        for proc in spares:
            proc.close()

    def size(self) -> int:
        with self._lock:
            return len(self._spares)

    def _maintain(self) -> None:
        while not self._stop.wait(self.check_every_s):
            now = time.monotonic()
            with self._lock:
                stale = [k for k, p in self._spares.items() if not p.alive() or now - p.born >= self.max_age_s]
                old = [self._spares.pop(k) for k in stale]
            for proc in old:
                proc.close()
            for key in list(self._keys):
                self.replenish(list(key))


_POOL: Pool | None = None
_POOL_LOCK = threading.Lock()


def start_pool(model: str, modes=tuple(PREFIX), max_age_s: float = SPARE_MAX_AGE_S) -> Pool | None:
    """Keep one pre-spawned, isolated process per mode ready. Idempotent; stopped at exit.
    Returns None after shutdown()."""
    global _POOL
    with _POOL_LOCK:
        if _CLOSED.is_set():
            return None
        if _POOL is None:
            _POOL = Pool(max_age_s=max_age_s)
            atexit.register(stop_pool)
        pool = _POOL
    pool.prewarm([_argv(system_prompt(m), model) for m in modes])
    return pool


def stop_pool() -> None:
    """Kill all spares. Safe to call more than once."""
    global _POOL
    with _POOL_LOCK:
        pool, _POOL = _POOL, None
    if pool is not None:
        pool.close()


def shutdown() -> None:
    """Server exit: stop the pool, refuse new calls and kill every pooled-path process, including
    calls in flight (their callers get ClaudeStepError). Idempotent; registered with atexit."""
    _CLOSED.set()
    stop_pool()
    with _LIVE_LOCK:
        live = list(_LIVE)
    for proc in live:
        proc.close()


atexit.register(shutdown)


def call_claude(content: list[dict], system_prompt: str, model: str, timeout: float,
                stop_early: bool = True) -> tuple[str, dict]:
    """Run one isolated call. Returns (result_text, meta). Raises ClaudeStepError.

    With a pool running, uses a pre-spawned process for this argv when one is ready (else a fresh
    one), and with stop_early returns as soon as the streamed text is a whole JSON object (every
    reply this module asks for is JSON only; a plain-text reply just waits for the result event).
    Without a pool, spawns a cold process and waits for the result event.
    """
    if _CLOSED.is_set():
        raise ClaudeStepError("Claude step is shutting down")
    argv = _argv(system_prompt, model)
    pool = _POOL
    if pool is not None:
        proc = pool.acquire(argv)
        warm = proc is not None
        try:
            if proc is None:
                proc = _Proc(argv)
            text, meta = proc.run(content, timeout, stop_early)
        finally:
            pool.replenish(argv)  # after the call, so the spawn doesn't compete with it
        meta["warm"] = warm
        return text, meta

    with tempfile.TemporaryDirectory(prefix="third-eye-claude-") as cwd:  # empty cwd: no project CLAUDE.md
        try:
            p = subprocess.run(argv, input=_user_line(content), capture_output=True, text=True,
                               timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired:
            raise ClaudeStepError(f"Claude timed out after {timeout:.0f}s")
    result = None
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "result":
            result = ev
    return _result_or_raise(result, p.returncode, p.stderr)


def parse(text: str) -> dict:
    text = re.sub(r"```(?:json)?", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in reply")
    return json.loads(text[start:end + 1])


def _coordinate_patterns(location: str | None) -> list[re.Pattern]:
    """The 1 dp location label ("51.5, -0.1") and each of its numbers on its own (sign optional)."""
    if not location:
        return []
    pats = [re.compile(re.escape(location))]
    for part in location.split(","):
        num = part.strip().lstrip("+-")
        if re.fullmatch(r"\d+\.\d+", num):
            pats.append(re.compile(rf"(?<![\d.]){re.escape(num)}(?![\d])"))
    return pats


def validate_prompt(mode: str, prompt, bpm: int, location: str | None) -> list[str]:
    """Problems with one mode's prompt (empty list = OK)."""
    if not isinstance(prompt, str) or not prompt.strip():
        return [f"{mode}: missing"]
    problems = []
    p = prompt.strip()
    prefix = PREFIX[mode]
    if not p.startswith(prefix):
        problems.append(f'{mode}: must begin with "{prefix}"')
    words = len(p.split())
    if not MIN_WORDS <= words <= MAX_WORDS:
        problems.append(f"{mode}: {words} words (aim for 40-70; must be {MIN_WORDS}-{MAX_WORDS})")
    if mode != "capture" and not re.search(rf"\b{bpm} BPM\b", p):
        problems.append(f'{mode}: must contain "{bpm} BPM"')
    if any(rx.search(p) for rx in _coordinate_patterns(location)):
        problems.append(f"{mode}: quotes the coordinates")
    for rx, why in FORBIDDEN:
        if rx.search(p):
            problems.append(f"{mode}: {why}")
    return problems


def validate(data, mode: str, bpm: int, location: str | None) -> list[str]:
    """Validate one call's reply object: {"prompt": "..."}."""
    if not isinstance(data, dict):
        return ["reply is not a JSON object"]
    return validate_prompt(mode, data.get("prompt"), bpm, location)


def encode_image(image_jpg: Path) -> str:
    """Base64 of the JPEG, computed once per run and shared by the three calls."""
    return base64.b64encode(Path(image_jpg).read_bytes()).decode()


@functools.cache
def _load_system_prompt(mode: str) -> str:
    rules = (PROMPTS_DIR / f"{mode}.md").read_text().strip()
    base = (PROMPTS_DIR / "base.md").read_text()
    return base.replace("{mode_rules}", rules).replace("{mode}", mode)


def system_prompt(mode: str, seconds: float | None = None, bpm: int | None = None) -> str:
    """The mode's system prompt. It is the same for every run (so it can be pre-spawned): the clip
    length and the BPM text go in the user message. seconds/bpm are accepted and ignored.

    Read from prompts/ once per process and cached, so the argv a call builds always matches the
    spares the pool spawned at warm-up. Editing a prompt file takes effect on server restart."""
    return _load_system_prompt(mode)


def write_prompt(mode: str, image_jpg: Path | str, descriptors: dict, seconds: float, model: str,
                 deadline: float) -> dict:
    """One isolated call for one mode. Returns {"prompt", "attempts", "calls": [...]}.

    image_jpg is a JPEG path or its base64 (from encode_image). One retry on a parse or
    validation failure, if the deadline (time.monotonic()) allows.
    """
    if mode not in PREFIX:
        raise ValueError(f"unknown mode {mode!r}")
    bpm = descriptors["bpm"]
    context = descriptors.get("context", {})
    location = context.get("approx_location")
    secs = f"{seconds:g}"
    payload = {"descriptors": descriptors[mode], "context": context}
    if mode != "capture":
        payload = {"bpm": f"{bpm} BPM", **payload}
    b64 = image_jpg if isinstance(image_jpg, str) else encode_image(image_jpg)
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
        {"type": "text", "text": f"Mode: {mode}. Clip length: {secs} seconds.\n"
                                 f"Camera descriptors:\n{json.dumps(payload, indent=1)}"},
    ]
    sys_prompt = system_prompt(mode)
    calls, last_problem = [], None
    for attempt in (1, 2):
        remaining = deadline - time.monotonic()
        if remaining < 10:
            break
        if last_problem:
            content = content + [{"type": "text", "text": f"Your previous reply was rejected: {last_problem}. Reply again with corrected JSON only."}]
        text, meta = call_claude(content, sys_prompt, model, timeout=min(45, remaining))
        calls.append(meta)
        try:
            data = parse(text)
        except (ValueError, json.JSONDecodeError) as e:
            last_problem = f"could not parse JSON ({e})"
            continue
        problems = validate(data, mode, bpm, location)
        if not problems:
            return {"prompt": data["prompt"].strip(), "attempts": attempt, "calls": calls}
        last_problem = "; ".join(problems)
    raise ClaudeStepError(f"Claude's {mode} prompt failed validation: {last_problem or 'out of time'}")
