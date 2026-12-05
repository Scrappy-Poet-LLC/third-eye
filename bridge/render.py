"""Render one clip with the local Stable Audio 3 (MLX) wrapper.

The wrapper is always called with an argument list (never a shell), stdin from
/dev/null, and all three model flags. Success means exit 0 AND the output WAV
exists with more than zero frames.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import wave
from pathlib import Path

try:
    from . import config
except ImportError:  # run as a plain script / module outside the package
    import config  # type: ignore[no-redef]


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


def render_clip(prompt: str, seconds: float, seed: int, out: Path, timeout: float = 30) -> dict:
    """Render `prompt` to `out` (WAV). Returns {'seconds_wall': float}."""
    out = Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    # A stale file must never be mistaken for this render's output.
    out.unlink(missing_ok=True)

    argv = [
        str(config.SA3_BIN),
        "--prompt", prompt,
        "--dit", "medium",
        "--decoder", "same-l",
        "--seconds", f"{seconds:g}",
        "--seed", str(seed),
        "--out", str(out),
    ]
    t0 = time.monotonic()
    try:
        p = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        raise RenderError(
            f"sa3 timed out after {timeout:g}s" + (f": {_tail(e.stderr)}" if e.stderr else "")
        ) from None
    except OSError as e:
        raise RenderError(f"could not start sa3 ({config.SA3_BIN}): {e.strerror or e}") from None
    wall = time.monotonic() - t0

    if p.returncode != 0:
        detail = _tail(p.stderr) or _tail(p.stdout) or "no output"
        raise RenderError(f"sa3 exited with code {p.returncode}: {detail}")
    if not out.exists():
        raise RenderError(f"sa3 exited 0 but wrote no file: {_tail(p.stderr) or _tail(p.stdout) or 'no output'}")
    if _frames(out) <= 0:
        raise RenderError(f"sa3 wrote an empty or unreadable WAV ({out.name}, seconds={seconds:g})")
    return {"seconds_wall": round(wall, 3)}


def warmup() -> dict:
    """Render a throwaway 2 s clip so the first real render is warm."""
    with tempfile.TemporaryDirectory(prefix="third-eye-warmup-") as d:
        return render_clip("ambient pad, soft, warm", 2, 1, Path(d) / "warmup.wav", timeout=120)


if __name__ == "__main__":  # manual smoke test: python3 -m bridge.render OUT.wav
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.gettempdir()) / "render-smoke.wav"
    print(render_clip("ambient pad, soft, warm", 3, int.from_bytes(os.urandom(3), "big"), target))
