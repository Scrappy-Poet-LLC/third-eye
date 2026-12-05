"""Paths and settings for the bridge. Environment overrides: SA3_DIR, CLIP_SECONDS, CLAUDE_MODEL, PORT."""
from __future__ import annotations

import os
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
RUNS_DIR = REPO_DIR / "runs"
CANNED_DIR = REPO_DIR / "demo" / "canned"
WEB_DIR = REPO_DIR / "web"

SA3_DIR = Path(os.environ.get("SA3_DIR") or (REPO_DIR.parent / "stable-audio-3" / "optimized" / "mlx")).resolve()
SA3_BIN = SA3_DIR / "sa3"

CLIP_SECONDS = float(os.environ.get("CLIP_SECONDS") or 7)  # default when a request doesn't pick one
MIN_SECONDS, MAX_SECONDS = 2.0, 60.0  # per-request range (?seconds=N on POST /api/runs)
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL") or "sonnet"

HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT") or 8000)
MAX_UPLOAD = 40 * 1024 * 1024

MODES_ORDER = ("score", "capture", "express")
