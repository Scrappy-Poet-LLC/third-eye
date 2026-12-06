"""render.py's worker management and CLI fallback, with stand-in processes (never the real sa3).

A temp SA3_DIR holds a fake `sa3` CLI and `.venv/bin/python` (a symlink to this python), and
WORKER_SCRIPT points at a fake worker that speaks the same JSON-lines protocol. The fake worker's
behaviour comes from SA3_DIR/behaviour: ok | crash | hang | error | nostart.
"""
import os
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
from bridge import render

WAV_WRITER = r"""
import wave
def write_wav(path, seconds, tag):
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100)
        w.writeframes(tag * int(44100 * seconds) * 4)
"""

FAKE_WORKER = WAV_WRITER + r"""
import json, os, sys, time
sa3_dir = sys.argv[sys.argv.index("--sa3-dir") + 1]
behave = lambda: open(os.path.join(sa3_dir, "behaviour")).read().strip()
if behave() == "nostart":
    print(json.dumps({"ready": False, "error": "weights missing"}), flush=True); sys.exit(1)
print(json.dumps({"ready": True, "load_s": 0.0, "pid": os.getpid()}), flush=True)
for line in sys.stdin:
    req = json.loads(line)
    behaviour = behave()
    if req.get("op") == "stats":
        print(json.dumps({"id": req["id"], "ok": True, "mem": {"active_gb": 1.0}}), flush=True); continue
    if behaviour == "crash":
        sys.exit(3)
    if behaviour == "hang":
        time.sleep(60)
    if behaviour == "error":
        print(json.dumps({"id": req["id"], "ok": False, "error": "bad prompt"}), flush=True); continue
    write_wav(req["out"], req["seconds"], b"\x01")
    with open(os.path.join(sa3_dir, "worker.log"), "a") as f:
        f.write(json.dumps(req) + "\n")
    print(json.dumps({"id": req["id"], "ok": True, "seconds_wall": 0.01, "stages": {"steps": req.get("steps", 8)}}), flush=True)
"""

FAKE_CLI = "#!{python}\n" + WAV_WRITER + r"""
import os, sys, time
args = sys.argv[1:]
get = lambda k: args[args.index(k) + 1]
sa3_dir = os.path.dirname(os.path.abspath(__file__))
if os.path.exists(os.path.join(sa3_dir, "cli_sleep")):
    time.sleep(float(open(os.path.join(sa3_dir, "cli_sleep")).read()))
assert get("--dit") == "medium" and get("--decoder") == "same-l"
write_wav(get("--out"), float(get("--seconds")), b"\x02")
with open(os.path.join(sa3_dir, "cli.log"), "a") as f:
    f.write(" ".join(args) + "\n")
"""


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.sa3 = root / "sa3dir"
        (self.sa3 / ".venv" / "bin").mkdir(parents=True)
        os.symlink(sys.executable, self.sa3 / ".venv" / "bin" / "python")
        cli = self.sa3 / "sa3"
        cli.write_text(FAKE_CLI.replace("{python}", sys.executable))
        cli.chmod(0o755)
        worker = root / "fake_worker.py"
        worker.write_text(FAKE_WORKER)
        self.behave("ok")
        self.out = root / "out" / "clip.wav"
        env = {k: v for k, v in os.environ.items() if k not in ("SA3_WORKER", "SA3_STEPS")}
        self.patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(render.config, "SA3_DIR", self.sa3),
            mock.patch.object(render.config, "SA3_BIN", cli),
            mock.patch.object(render, "WORKER_SCRIPT", worker),
            mock.patch.object(render, "_log"),
        ]
        for p in self.patches:
            p.start()
        self.mgr = render._Manager()
        self.patches.append(mock.patch.object(render, "_MANAGER", self.mgr))
        self.patches[-1].start()

    def tearDown(self):
        self.mgr.stop()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def behave(self, what: str) -> None:
        (self.sa3 / "behaviour").write_text(what)

    def log_lines(self, name: str) -> list[str]:
        f = self.sa3 / name
        return f.read_text().splitlines() if f.exists() else []

    def tag(self) -> bytes:
        with wave.open(str(self.out), "rb") as w:
            return w.readframes(1)[:1]

    def frames(self) -> int:
        with wave.open(str(self.out), "rb") as w:
            return w.getnframes()

    def wait_ready(self, timeout=10):
        deadline = time.monotonic() + timeout
        while not self.mgr.ready.is_set() and time.monotonic() < deadline:
            time.sleep(0.02)
        return self.mgr.ready.is_set()

    # ------------------------------------------------------------------ tests

    def test_worker_path(self):
        self.assertTrue(render.start_worker(wait=True))
        r = render.render_clip("soft pad", 7, 42, self.out, timeout=10)
        self.assertEqual(r["via"], "worker")
        self.assertEqual(self.tag(), b"\x01")
        self.assertEqual(self.frames(), 7 * 44100)
        self.assertEqual(self.log_lines("cli.log"), [])
        self.assertEqual(render.worker_stats()["active_gb"], 1.0)

    def test_steps_default_and_override(self):
        render.start_worker(wait=True)
        self.assertEqual(render.render_clip("p", 2, 1, self.out)["stages"], {"steps": 8})
        with mock.patch.dict(os.environ, {"SA3_STEPS": "4"}):
            self.assertEqual(render.render_clip("p", 2, 1, self.out)["stages"], {"steps": 4})

    def test_cli_when_worker_not_started(self):
        r = render.render_clip("soft pad", 3, 42, self.out, timeout=20)
        self.assertEqual(r["via"], "cli")
        self.assertEqual(self.tag(), b"\x02")
        line = self.log_lines("cli.log")[0]
        self.assertIn("--seconds 3", line)
        self.assertIn("--seed 42", line)

    def test_disabled(self):
        with mock.patch.dict(os.environ, {"SA3_WORKER": "0"}):
            mgr = render._Manager()
        with mock.patch.object(render, "_MANAGER", mgr):
            self.assertFalse(render.start_worker(wait=True))
            self.assertEqual(render.render_clip("p", 2, 1, self.out, timeout=20)["via"], "cli")

    def test_worker_fails_to_start_uses_cli(self):
        self.behave("nostart")
        self.assertFalse(render.start_worker(wait=True))
        self.assertEqual(render.render_clip("p", 2, 1, self.out, timeout=20)["via"], "cli")

    def test_crash_falls_back_and_restarts(self):
        render.start_worker(wait=True)
        first = self.mgr.worker.proc
        self.behave("crash")
        r = render.render_clip("p", 2, 1, self.out, timeout=20)
        self.assertEqual(r["via"], "cli")  # same call, recovered on the CLI
        self.assertEqual(self.tag(), b"\x02")
        self.assertIsNotNone(first.poll())
        self.behave("ok")
        self.assertTrue(self.wait_ready())  # restarted in the background
        self.assertEqual(render.render_clip("p", 2, 1, self.out, timeout=20)["via"], "worker")

    def test_error_reply_falls_back(self):
        self.behave("error")
        render.start_worker(wait=True)
        self.assertEqual(render.render_clip("p", 2, 1, self.out, timeout=20)["via"], "cli")

    def test_hang_times_out_without_cli(self):
        self.behave("hang")
        render.start_worker(wait=True)
        hung = self.mgr.worker.proc
        t = time.monotonic()
        with self.assertRaises(render.RenderError) as cm:
            render.render_clip("p", 2, 1, self.out, timeout=1.0)
        self.assertLess(time.monotonic() - t, 3)
        self.assertIn("timed out", str(cm.exception))
        self.assertIsNotNone(hung.poll())  # killed
        self.assertEqual(self.log_lines("cli.log"), [])

    def test_stop_kills_worker_and_blocks_restart_and_cli(self):
        render.start_worker(wait=True)
        proc = self.mgr.worker.proc
        render.stop_worker()
        self.assertIsNotNone(proc.poll())
        self.assertFalse(render.start_worker(wait=True))
        with self.assertRaises(render.RenderError):
            render.render_clip("p", 2, 1, self.out, timeout=20)
        self.assertEqual(self.log_lines("cli.log"), [])
        self.assertIsNone(self.mgr.worker)

    def test_stop_kills_cli_render_in_flight(self):
        (self.sa3 / "cli_sleep").write_text("30")
        errors = []

        def go():
            try:
                render.render_clip("p", 2, 1, self.out, timeout=40)
            except render.RenderError as e:
                errors.append(str(e))
        th = threading.Thread(target=go)
        th.start()
        deadline = time.monotonic() + 5
        while not render._CLI_PROCS and time.monotonic() < deadline:
            time.sleep(0.02)
        procs = list(render._CLI_PROCS)
        self.assertEqual(len(procs), 1)
        render.stop_worker()
        th.join(10)
        self.assertFalse(th.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsNotNone(procs[0].poll())
        self.assertEqual(render._CLI_PROCS, set())

    def test_stale_output_never_counts(self):
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self.out.write_bytes(b"stale")
        self.behave("error")
        render.start_worker(wait=True)
        (self.sa3 / "sa3").write_text("#!/bin/sh\nexit 0\n")  # CLI "succeeds" without writing
        with self.assertRaises(render.RenderError):
            render.render_clip("p", 2, 1, self.out, timeout=20)
        self.assertFalse(self.out.exists())

    def test_warmup_starts_worker(self):
        r = render.warmup()
        self.assertTrue(r["worker"])
        self.assertEqual(r["via"], "worker")
        req = self.log_lines("worker.log")
        self.assertEqual(len(req), 1)
        self.assertIn('"seconds": 2.0', req[0])


class WorkerCacheLimit(unittest.TestCase):
    """sa3_worker caps MLX's buffer cache (it would otherwise grow with every new clip length)."""

    def setUp(self):
        from bridge import sa3_worker
        self.w = sa3_worker

    def test_top_level_api(self):
        calls = []
        mx = type("MX", (), {"set_cache_limit": staticmethod(calls.append)})
        self.assertTrue(self.w._set_cache_limit(mx, self.w.CACHE_LIMIT_B))
        self.assertEqual(calls, [int(1.5e9)])

    def test_older_metal_api(self):
        calls = []
        metal = type("Metal", (), {"set_cache_limit": staticmethod(calls.append)})
        mx = type("MX", (), {"metal": metal})
        self.assertTrue(self.w._set_cache_limit(mx, 123))
        self.assertEqual(calls, [123])

    def test_missing_api_is_harmless(self):
        self.assertFalse(self.w._set_cache_limit(type("MX", (), {}), 123))


if __name__ == "__main__":
    unittest.main()
