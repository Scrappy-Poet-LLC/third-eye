"""Run the real bridge with a simulated camera board instead of the USB one (for tests and UI work).

    .venv/bin/python tests/sim_server.py --port 8790            # full server: warm-up, Claude, sa3
    NO_WARMUP=1 .venv/bin/python tests/sim_server.py --port 8790

The simulated board (tests/sim_board.py) streams a moving test picture as the live preview and
returns a synthetic 1600x1200 sunset photo, with sensor readings for 1/30 s at ISO 200, when a
photo is taken. Everything else is the normal server. Ctrl-C or SIGTERM stops it.
To exercise a camera dropping out: `kill -USR1 <pid>` unplugs the simulated board, `kill -USR2 <pid>` plugs it back.
"""
import argparse
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "bridge"))

import camera  # noqa: E402
import config  # noqa: E402
import server  # noqa: E402
from sim_board import SimBoard  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, required=True)
    args = ap.parse_args()
    if camera.serial is None:
        sys.exit("pyserial is needed for the simulated board too: use .venv/bin/python")
    config.PORT = args.port
    board = SimBoard(frame_interval=0.066).start()
    signal.signal(signal.SIGUSR1, lambda *_: board.unplug())
    signal.signal(signal.SIGUSR2, lambda *_: board.plug())
    try:
        server.main(camera_override=camera.Camera(find=board.find, boot_wait=0.2))
    finally:
        board.unplug()


if __name__ == "__main__":
    main()
