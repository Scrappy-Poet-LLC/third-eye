"""Run orchestration: intake checks, the async pipeline, run.json, the busy lock, warm-up.

One run (or the warm-up) at a time, guarded by BUSY. The HTTP layer calls accept(), which
does the synchronous checks and returns a run id; the rest happens on background threads (three concurrent prompt calls,
which feed one render worker that renders strictly one clip at a time).
Full GPS is never logged or written: only media.redact_gps() output is persisted.
"""
from __future__ import annotations

import json
import os
import queue
import re
import secrets
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import claude_step
import config
import exif_map
import media
import render
from render import RenderError, render_clip, warmup

RUN_ID = re.compile(r"^[0-9a-f]{12}$|^canned$")
BUSY = threading.Lock()
WARMED = threading.Event()  # set when the start-up warm-up has finished (see audio_ready)
CLAUDE_BUDGET_S = 100  # per mode call: two 45 s attempts plus slack (the calls run concurrently)
RENDER_TIMEOUT_S = 30


class Rejected(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def log(msg: str) -> None:
    print(f"[third-eye] {msg}", file=sys.stderr, flush=True)


def run_dir(run_id: str) -> Path | None:
    """Folder for a validated id, else None. The id is checked before any path is built."""
    if not isinstance(run_id, str) or not RUN_ID.match(run_id):
        return None
    return config.CANNED_DIR if run_id == "canned" else config.RUNS_DIR / run_id


def read_run_json(run_id: str) -> bytes | None:
    d = run_dir(run_id)
    if d is None:
        return None
    try:
        return (d / "run.json").read_bytes()
    except OSError:
        return None


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    os.replace(tmp, path)


# ---------------------------------------------------------------- intake (synchronous)

NOT_AN_IMAGE = "That file isn't an image this Mac can open."


def accept(data: bytes, seconds: float | None = None) -> str:
    """Validate an upload, take the busy lock and start the pipeline. Returns the run id.

    Any image format macOS can decode is accepted; what a photo must have is its camera settings.
    Raises Rejected(415|422|409). Size is checked by the caller before the body is read.
    """
    if not data:
        raise Rejected(415, NOT_AN_IMAGE)

    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".incoming-", suffix=".upload", dir=config.RUNS_DIR)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if not media.decodable(tmp):
            raise Rejected(415, NOT_AN_IMAGE)
        try:
            exif = media.read_exif(tmp)
        except Exception:
            raise Rejected(415, "Couldn't read that photo's metadata.")
        ext = media.file_ext(exif)
        try:
            exif_map.require_settings(exif)
        except exif_map.MissingCameraSettings as e:
            raise Rejected(422, str(e))

        if not BUSY.acquire(blocking=False):
            raise Rejected(409, "Busy (warming up or working on another photo). Try again in a moment.")
        try:
            run_id = secrets.token_hex(6)
            d = config.RUNS_DIR / run_id
            (d / "raw").mkdir(parents=True)
            original = d / f"original.{ext}"
            os.replace(tmp, original)
            run = _new_run(run_id, seconds or config.CLIP_SECONDS)
            _write_json(d / "run.json", run)
            threading.Thread(target=_pipeline, args=(run, d, original, exif),
                             name=f"run-{run_id}", daemon=True).start()
        except BaseException:
            BUSY.release()
            raise
        return run_id
    finally:
        tmp.unlink(missing_ok=True)


def _new_run(run_id: str, seconds: float) -> dict:
    return {
        "id": run_id,
        "status": "running",
        "stage": "reading camera",
        "image": None,
        "clips": {m: None for m in config.MODES_ORDER},
        "order": [],    # modes in the order their clips became ready (the page plays in this order)
        "errors": {},   # mode -> message, for modes that failed while others carried on
        "error": None,  # set only when the whole run failed
        "prompts": {},
        "seeds": {},
        "descriptors": None,
        "timings": {},
        "levels": {},
        "seconds": seconds,
    }


# ---------------------------------------------------------------- pipeline (background)

def _pipeline(run: dict, d: Path, original: Path, exif: dict) -> None:
    """Runs with BUSY held; always releases it.

    The three prompt calls run concurrently. This thread is the single render worker: it takes
    prompts off a queue in the order they complete and renders strictly one clip at a time.
    A mode that fails (prompt or render) is recorded in run["errors"]; the others carry on.
    """
    t_start = time.monotonic()
    lock = threading.Lock()  # guards `run` and run.json/prompts.json writes (several threads)
    prompts_out: dict = {}
    prompt_threads: list[threading.Thread] = []
    deadline = time.monotonic() + CLAUDE_BUDGET_S

    def update(fn) -> None:
        """Apply fn to `run` and publish run.json. A failed write (e.g. disk full) is logged, not
        raised: the in-memory run stays right, the next write catches up, and other modes carry on."""
        with lock:
            fn()
            try:
                _write_json(d / "run.json", run)
            except Exception:
                traceback.print_exc()

    def since_start() -> float:
        return round(time.monotonic() - t_start, 2)

    try:
        try:
            _write_json(d / "exif.json", media.redact_gps(exif))

            t = time.monotonic()
            media.normalise(original, d / "image.jpg", exif.get("Orientation"))
            descriptors = exif_map.describe(exif)
            _write_json(d / "descriptors.json", descriptors)

            def ready():
                run["image"] = "image.jpg"
                run["descriptors"] = descriptors
                run["timings"]["reading_camera"] = round(time.monotonic() - t, 2)
                run["timings"].update({m: {} for m in config.MODES_ORDER})
                run["stage"] = "imagining"
            update(ready)

            image_b64 = claude_step.encode_image(d / "image.jpg")
            deadline = time.monotonic() + CLAUDE_BUDGET_S
            ready_q: queue.Queue = queue.Queue()

            def prompt_worker(mode: str) -> None:
                result, err = None, None
                try:
                    result = claude_step.write_prompt(mode, image_b64, descriptors, run["seconds"],
                                                      config.CLAUDE_MODEL, deadline)
                except claude_step.ClaudeStepError as e:
                    err = str(e)
                except Exception:
                    traceback.print_exc()
                    err = f"Something went wrong while imagining {mode}."
                finally:
                    def record():
                        run["timings"][mode]["prompt_ready_s"] = since_start()
                        if result is not None:
                            run["prompts"][mode] = result["prompt"]
                            prompts_out[mode] = result
                            _write_json(d / "prompts.json", prompts_out)
                        else:
                            run["errors"][mode] = err or "no prompt"
                    try:
                        update(record)
                    except Exception:
                        traceback.print_exc()
                    ready_q.put((mode, result))  # always, so the render worker never waits forever

            for mode in config.MODES_ORDER:
                th = threading.Thread(target=prompt_worker, args=(mode,), name=f"prompt-{run['id']}-{mode}",
                                      daemon=True)
                prompt_threads.append(th)
                th.start()

            for _ in config.MODES_ORDER:
                if ready_q.empty() and run["stage"] != "imagining":
                    update(lambda: run.update(stage="imagining"))  # waiting on the next prompt
                mode, result = ready_q.get()
                if result is None:
                    log(f"run {run['id']} {mode}: {run['errors'].get(mode)}")
                    continue
                _render_one(run, d, mode, result["prompt"], update, since_start)

            def finish():
                run["timings"]["total"] = since_start()
                if run["order"]:
                    run["status"] = run["stage"] = "done"
                else:
                    run["status"] = run["stage"] = "error"
                    run["error"] = "No clips could be made. " + "; ".join(
                        f"{m}: {msg}" for m, msg in run["errors"].items())
            update(finish)
            log(f"run {run['id']} {run['status']} in {run['timings']['total']}s"
                + (f" ({len(run['errors'])} mode(s) failed)" if run["errors"] else ""))
        except (claude_step.ClaudeStepError, RenderError, exif_map.MissingCameraSettings) as e:
            _fail(run, update, str(e))
        except Exception:
            traceback.print_exc()
            _fail(run, update, f"Something went wrong while {run['stage']}.")
    finally:
        # If the render loop bailed out early, the prompt calls may still be running: wait for
        # them (bounded by their own budget) so the next run can't stack more than 3 Claude calls.
        for th in prompt_threads:
            th.join(timeout=max(0.0, deadline - time.monotonic()) + 5)
        BUSY.release()


def _render_one(run: dict, d: Path, mode: str, prompt: str, update, since_start) -> None:
    """Render and level one clip, publishing it to run.json; a failure is recorded per mode."""
    seed = secrets.randbelow(2**31 - 1)

    def start():
        run["stage"] = f"rendering {mode}"
        run["seeds"][mode] = seed
        run["timings"][mode]["render_start_s"] = since_start()
    update(start)
    try:
        render_clip(prompt, run["seconds"], seed, d / "raw" / f"{mode}.wav", timeout=RENDER_TIMEOUT_S + run["seconds"])
        levels = media.level(d / "raw" / f"{mode}.wav", d / f"{mode}.wav")
        err = None
    except RenderError as e:
        err = str(e)
    except Exception:
        traceback.print_exc()
        err = f"Something went wrong while rendering {mode}."

    def done():
        if err is None:
            run["levels"][mode] = levels
            run["clips"][mode] = f"{mode}.wav"
            run["order"].append(mode)
            run["timings"][mode]["clip_ready_s"] = since_start()
        else:
            run["errors"][mode] = err
    update(done)
    if err:
        log(f"run {run['id']} {mode}: {err}")


def _fail(run: dict, update, message: str) -> None:
    log(f"run {run['id']} failed at {run['stage']!r}: {message}")

    def failed():
        run["status"] = "error"
        run["error"] = message
        run["stage"] = "error"
    try:
        update(failed)  # under the run lock, so it can't race a prompt thread's write
    except Exception:
        traceback.print_exc()


# ---------------------------------------------------------------- warm-up

def start_warmup() -> threading.Thread:
    """Get everything warm in the background. Holds BUSY, so uploads get 409 meanwhile.

    1. Pre-spawn one isolated `claude -p` per mode (claude_step.start_pool; milliseconds), so a
       run's three calls skip the CLI start-up.
    2. In parallel: start the persistent sa3 worker and render a 2 s throwaway clip
       (render.warmup), and make one trivial cold Claude call (warms auth and the disk cache).
    """
    BUSY.acquire()  # taken here, synchronously, so nothing can slip in before the thread starts

    def warm_sa3() -> None:
        t = time.monotonic()
        try:
            r = warmup()
            log(f"warm-up: sa3 ok via {r.get('via', '?')} ({time.monotonic() - t:.1f}s)")
        except Exception as e:
            log(f"warm-up: sa3 failed: {e}")

    def warm_claude() -> None:
        t = time.monotonic()
        try:
            claude_step.call_claude([{"type": "text", "text": "Reply OK"}], "Reply with the word OK only.",
                                    config.CLAUDE_MODEL, timeout=45)
            log(f"warm-up: claude ok ({time.monotonic() - t:.1f}s)")
        except Exception as e:
            log(f"warm-up: claude failed: {e}")

    def work() -> None:
        try:
            if config.CLAUDE_POOL:
                try:
                    claude_step.start_pool(config.CLAUDE_MODEL)
                    log("warm-up: claude spares spawned (one per mode)")
                except Exception as e:
                    log(f"warm-up: claude pool failed, calls will spawn cold: {e}")
            th = threading.Thread(target=warm_claude, name="warmup-claude", daemon=True)
            th.start()
            warm_sa3()
            th.join()
        finally:
            WARMED.set()
            BUSY.release()
            log("ready")

    th = threading.Thread(target=work, name="warmup", daemon=True)
    th.start()
    return th


def shutdown() -> None:
    """Server exit: kill the Claude spares and any call in flight, and the sa3 worker (and any
    CLI render in flight). Idempotent; both modules also do this at interpreter exit."""
    for fn in (claude_step.shutdown, render.stop_worker):
        try:
            fn()
        except Exception:
            traceback.print_exc()


def is_busy() -> bool:
    return BUSY.locked()


def audio_ready() -> bool:
    """For GET /api/status: the warm-up has finished and the sa3 worker is up (False with NO_WARMUP=1)."""
    return WARMED.is_set() and render.worker_ready()

