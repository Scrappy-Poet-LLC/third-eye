"""Pipeline scheduling: concurrent prompt calls feeding one strictly serial render worker.

write_prompt, render_clip, normalise and level are faked: no Claude, sa3, sips or exiftool runs.
"""
import json
import random
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import _path

sys.path.insert(0, str(_path.REPO / "bridge"))  # pipeline uses flat imports, as when run by server.py
import pipeline  # noqa: E402

MODES = ("score", "capture", "express")
DESC = {"bpm": 90, "capture": ["a"], "score": ["b"], "express": ["c"], "context": {}, "settings": {}}


class Harness:
    def __init__(self, prompt_delay: dict, render_delay=0.08, fail_prompt=(), fail_render=()):
        self.prompt_delay, self.render_delay = prompt_delay, render_delay
        self.fail_prompt, self.fail_render = set(fail_prompt), set(fail_render)
        self.lock = threading.Lock()
        self.prompt_done = []   # (mode, t) in completion order
        self.renders = []       # (mode, start, end)
        self.active = 0
        self.max_active = 0
        self.snapshots_bad = 0

    def write_prompt(self, mode, image, descriptors, seconds, model, deadline):
        assert isinstance(image, str)  # base64 computed once per run, not per call
        time.sleep(self.prompt_delay[mode])
        with self.lock:
            self.prompt_done.append((mode, time.monotonic()))
        if mode in self.fail_prompt:
            raise pipeline.claude_step.ClaudeStepError(f"{mode} prompt failed validation")
        return {"prompt": f"prompt for {mode}", "attempts": 1, "calls": []}

    def render_clip(self, prompt, seconds, seed, out, timeout):
        mode = Path(out).stem
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        start = time.monotonic()
        time.sleep(self.render_delay)
        with self.lock:
            self.active -= 1
            self.renders.append((mode, start, time.monotonic()))
        if mode in self.fail_render:
            raise pipeline.RenderError("sa3 exited with code 1: boom")
        Path(out).write_bytes(b"RIFF")
        return {"seconds_wall": self.render_delay}

    def run(self):
        tmp = tempfile.TemporaryDirectory()
        d = Path(tmp.name) / "abcdef012345"
        (d / "raw").mkdir(parents=True)
        original = d / "original.jpg"
        original.write_bytes(b"\xff\xd8\xff")
        run = pipeline._new_run("abcdef012345", 7.0)

        stop = threading.Event()

        def poll():  # a reader like the HTTP handler: run.json must always parse
            while not stop.is_set():
                try:
                    json.loads((d / "run.json").read_text())
                except FileNotFoundError:
                    pass
                except ValueError:
                    self.snapshots_bad += 1
                time.sleep(0.002)

        patches = [
            mock.patch.object(pipeline.claude_step, "write_prompt", side_effect=self.write_prompt),
            mock.patch.object(pipeline, "render_clip", side_effect=self.render_clip),
            mock.patch.object(pipeline.media, "normalise", side_effect=lambda src, dst, o: Path(dst).write_bytes(b"jpg")),
            mock.patch.object(pipeline.media, "redact_gps", side_effect=lambda e: {}),
            mock.patch.object(pipeline.media, "level", side_effect=lambda src, dst: Path(dst).write_bytes(b"RIFF") and {"gain_db": 0}),
            mock.patch.object(pipeline.exif_map, "describe", return_value=DESC),
            mock.patch.object(pipeline, "log"),
        ]
        for p in patches:
            p.start()
        poller = threading.Thread(target=poll, daemon=True)
        try:
            self.assert_lock_free()
            pipeline.BUSY.acquire()
            self.t0 = time.monotonic()
            poller.start()
            pipeline._pipeline(run, d, original, {})
        finally:
            stop.set()
            for p in patches:
                p.stop()
        poller.join()
        self.on_disk = json.loads((d / "run.json").read_text())
        self.prompts_json = json.loads((d / "prompts.json").read_text()) if (d / "prompts.json").exists() else None
        tmp.cleanup()
        return run

    @staticmethod
    def assert_lock_free():
        assert not pipeline.BUSY.locked(), "BUSY held before the test started"


class Scheduling(unittest.TestCase):
    def check_serial_and_ordered(self, h: Harness, run: dict):
        self.assertFalse(pipeline.BUSY.locked(), "lock not released")
        self.assertEqual(h.max_active, 1, "renders overlapped")
        spans = sorted(h.renders, key=lambda r: r[1])
        for (_, _, end), (_, start, _) in zip(spans, spans[1:]):
            self.assertLessEqual(end, start, "renders overlapped")
        ok_prompts = [m for m, _ in h.prompt_done if m not in h.fail_prompt]
        self.assertEqual([m for m, _, _ in spans], ok_prompts, "render order != prompt completion order")
        # the first render starts as soon as the first good prompt arrives, not after all three
        first_prompt_t = next(t for m, t in h.prompt_done if m not in h.fail_prompt)
        self.assertLess(spans[0][1] - first_prompt_t, 0.05)
        self.assertLess(spans[0][1], h.prompt_done[-1][1])
        self.assertEqual(h.snapshots_bad, 0, "a reader saw a half-written run.json")
        self.assertEqual(h.on_disk, json.loads(json.dumps(run)))

    def test_random_delays(self):
        rng = random.Random(1234)
        for i in range(4):
            delays = dict(zip(MODES, rng.sample([0.02, 0.15, 0.3], 3)))
            with self.subTest(delays=delays):
                h = Harness(delays)
                run = h.run()
                self.check_serial_and_ordered(h, run)
                self.assertEqual(run["status"], "done")
                self.assertEqual(run["stage"], "done")
                self.assertEqual(run["errors"], {})
                self.assertIsNone(run["error"])
                self.assertEqual(run["order"], [m for m, _ in h.prompt_done])
                self.assertEqual(run["clips"], {m: f"{m}.wav" for m in MODES})
                self.assertEqual(run["prompts"], {m: f"prompt for {m}" for m in MODES})
                self.assertEqual(set(h.prompts_json), set(MODES))
                self.assertEqual(set(run["seeds"]), set(MODES))
                for m in MODES:
                    t = run["timings"][m]
                    self.assertLessEqual(t["prompt_ready_s"], t["render_start_s"])
                    self.assertLess(t["render_start_s"], t["clip_ready_s"])
                self.assertIn("total", run["timings"])

    def test_prompts_are_concurrent(self):
        h = Harness({"score": 0.3, "capture": 0.3, "express": 0.3}, render_delay=0.01)
        t0 = time.monotonic()
        h.run()
        # three 0.3 s calls in parallel finish together, not one after another (0.9 s)
        self.assertLess(max(t for _, t in h.prompt_done) - t0, 0.6)

    def test_slow_renders_queue_up(self):
        # all prompts arrive while the first clip is still rendering: they wait their turn
        h = Harness({"score": 0.01, "capture": 0.03, "express": 0.05}, render_delay=0.15)
        run = h.run()
        self.check_serial_and_ordered(h, run)
        self.assertEqual(run["order"], ["score", "capture", "express"])

    def test_one_prompt_fails(self):
        h = Harness({"score": 0.05, "capture": 0.1, "express": 0.2}, fail_prompt={"capture"})
        run = h.run()
        self.check_serial_and_ordered(h, run)
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["order"], ["score", "express"])
        self.assertIsNone(run["clips"]["capture"])
        self.assertEqual(set(run["errors"]), {"capture"})
        self.assertIn("validation", run["errors"]["capture"])
        self.assertIsNone(run["error"])
        self.assertNotIn("capture", run["prompts"])

    def test_one_render_fails(self):
        h = Harness({"score": 0.05, "capture": 0.1, "express": 0.2}, fail_render={"score"})
        run = h.run()
        self.assertEqual(h.max_active, 1)
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["order"], ["capture", "express"])
        self.assertEqual(set(run["errors"]), {"score"})
        self.assertIn("sa3", run["errors"]["score"])
        self.assertEqual([m for m, _, _ in sorted(h.renders, key=lambda r: r[1])], ["score", "capture", "express"])

    def test_all_fail(self):
        h = Harness({"score": 0.02, "capture": 0.04, "express": 0.06}, fail_prompt={"score", "capture"},
                    fail_render={"express"})
        run = h.run()
        self.assertFalse(pipeline.BUSY.locked())
        self.assertEqual(run["status"], "error")
        self.assertEqual(run["stage"], "error")
        self.assertEqual(run["order"], [])
        self.assertEqual(set(run["errors"]), set(MODES))
        self.assertTrue(run["error"])
        self.assertEqual(h.on_disk["status"], "error")


class Robustness(unittest.TestCase):
    def test_run_json_write_failure_does_not_sink_the_run(self):
        # disk full while publishing "rendering ..." snapshots: logged, and every mode still renders
        real = pipeline._write_json

        def flaky(path, data):
            if path.name == "run.json" and str(data.get("stage", "")).startswith("rendering"):
                raise OSError(28, "No space left on device")
            real(path, data)

        h = Harness({"score": 0.01, "capture": 0.2, "express": 0.2}, render_delay=0.01)
        with mock.patch.object(pipeline, "_write_json", side_effect=flaky), \
                mock.patch.object(pipeline.traceback, "print_exc"):
            run = h.run()
        self.assertFalse(pipeline.BUSY.locked())
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["errors"], {})
        self.assertEqual(sorted(run["order"]), sorted(MODES))
        self.assertEqual(h.on_disk["status"], "done")

    def test_lock_held_until_prompt_calls_finish(self):
        # the render loop dies early: BUSY must not be released while Claude calls are still running
        h = Harness({"score": 0.01, "capture": 0.3, "express": 0.3}, render_delay=0.01)
        released_with_live_prompts = []
        real_release = pipeline.BUSY.release

        class SpyLock:
            def __getattr__(self, name):
                return getattr(real_lock, name)

            def release(self):
                released_with_live_prompts.append(
                    [t.name for t in threading.enumerate() if t.name.startswith("prompt-") and t.is_alive()])
                real_release()

        real_lock = pipeline.BUSY
        with mock.patch.object(pipeline, "_render_one", side_effect=RuntimeError("boom")), \
                mock.patch.object(pipeline, "BUSY", SpyLock()), \
                mock.patch.object(pipeline.traceback, "print_exc"):
            run = h.run()
        self.assertEqual(released_with_live_prompts, [[]])
        self.assertFalse(real_lock.locked())
        self.assertEqual(run["status"], "error")
        self.assertEqual(h.on_disk["status"], "error")  # late prompt writes keep the failed status
        self.assertEqual(set(run["prompts"]), set(MODES))


class WarmupAndShutdown(unittest.TestCase):
    def run_warmup(self, pool_on=True, sa3_fails=False):
        events = []

        def ev(name, delay=0.0, exc=None):
            def f(*a, **k):
                events.append((name, time.monotonic()))
                time.sleep(delay)
                if exc:
                    raise exc
                return {"via": "worker"} if name == "sa3" else ("OK", {})
            return f

        with mock.patch.object(pipeline.config, "CLAUDE_POOL", pool_on), \
                mock.patch.object(pipeline.claude_step, "start_pool", side_effect=ev("pool")) as sp, \
                mock.patch.object(pipeline, "warmup", side_effect=ev("sa3", 0.2, RuntimeError("no") if sa3_fails else None)), \
                mock.patch.object(pipeline.claude_step, "call_claude", side_effect=ev("claude", 0.2)), \
                mock.patch.object(pipeline, "log"):
            self.assertFalse(pipeline.BUSY.locked())
            t0 = time.monotonic()
            th = pipeline.start_warmup()
            self.assertTrue(pipeline.BUSY.locked())  # uploads get 409 until warm
            th.join(5)
            took = time.monotonic() - t0
        self.assertFalse(pipeline.BUSY.locked())
        return [n for n, _ in events], took, sp

    def test_pool_first_then_sa3_and_claude_in_parallel(self):
        names, took, sp = self.run_warmup()
        self.assertEqual(names[0], "pool")
        self.assertEqual(sorted(names[1:]), ["claude", "sa3"])
        sp.assert_called_once_with(pipeline.config.CLAUDE_MODEL)
        self.assertLess(took, 0.35)  # 0.2 s + 0.2 s run side by side

    def test_pool_disabled(self):
        names, _, sp = self.run_warmup(pool_on=False)
        sp.assert_not_called()
        self.assertEqual(sorted(names), ["claude", "sa3"])

    def test_sa3_failure_still_releases(self):
        names, _, _ = self.run_warmup(sa3_fails=True)
        self.assertIn("claude", names)

    def test_shutdown_stops_both_even_if_one_fails(self):
        with mock.patch.object(pipeline.claude_step, "shutdown", side_effect=RuntimeError("x")) as cs_down, \
                mock.patch.object(pipeline.render, "stop_worker") as stop, \
                mock.patch.object(pipeline.traceback, "print_exc"):
            pipeline.shutdown()
        cs_down.assert_called_once()
        stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
