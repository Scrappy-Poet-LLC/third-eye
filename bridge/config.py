"""Paths and settings for the bridge. Environment overrides: SA3_DIR, CLIP_SECONDS, CLAUDE_MODEL, CLAUDE_POOL, PORT.

render.py also reads SA3_WORKER (0 = sa3 CLI per clip) and SA3_STEPS (sampling steps; unset = 8).
"""
from __future__ import annotations

import os
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
RUNS_DIR = REPO_DIR / "runs"
CANNED_DIR = REPO_DIR / "demo" / "canned"
WEB_DIR = REPO_DIR / "web"

SA3_DIR = Path(os.environ.get("SA3_DIR") or (REPO_DIR.parent / "stable-audio-3" / "optimized" / "mlx")).resolve()
SA3_BIN = SA3_DIR / "sa3"

CLIP_SECONDS = float(os.environ.get("CLIP_SECONDS") or 30)  # default when a request doesn't pick one
MIN_SECONDS, MAX_SECONDS = 2.0, 60.0  # per-request range (?seconds=N on POST /api/runs)
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL") or "sonnet"
CLAUDE_POOL = os.environ.get("CLAUDE_POOL", "1").strip() != "0"  # pre-spawn one claude -p per mode at warm-up

HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT") or 8000)
MAX_UPLOAD = 40 * 1024 * 1024

MODES_ORDER = ("score", "capture", "express")

# USB camera (bridge/camera.py): found automatically by its Espressif USB vendor id; no overrides.
CAMERA_BAUD = 115200
CAMERA_BOOT_WAIT_S = 2.0        # the board may restart when the port opens
CAMERA_RETRY_S = 2.0            # discovery/reconnect interval while it is missing
CAMERA_CAPTURE_TIMEOUT_S = 15.0  # 'c' -> IMG packet
