# third-eye

Turns a photo into three short audio clips. It reads the camera settings from the photo's EXIF
(shutter, aperture, ISO, light, focal length, time and coarse location) and maps them to sound
descriptors with fixed rules. Three isolated Claude CLI calls, run at the same time, each look at
the photo and the descriptors and write one Stable Audio prompt:

- **score**: music that scores the photo like a film still
- **capture**: the literal sounds of the scene
- **express**: abstract sound design based on the photo's textures and light

Stable Audio 3 Medium renders the prompts locally (MLX), strictly one at a time, starting as soon
as the first prompt arrives; the others queue in the order they arrive. Rendering goes through a
persistent worker process that keeps the models loaded, and one `claude -p` per mode is spawned
ahead of time, so neither pays its start-up cost during a run. The clips are levelled and
get a short fade-out. The web page shows the USB camera's live preview, takes the photo (CAPTURE
button or Space) and shows the three takes in a fixed order (A capture, B score, C express), each with
its waveform and a play button, with no autoplay. If one mode fails, the run still finishes with the
others and notes the failure. See `docs/spec.md` for the design.

## Prerequisites

- macOS with `python3` (3.12+) and [uv](https://docs.astral.sh/uv/). The bridge uses the standard
  library plus one pinned package, `pyserial` (for the USB camera), installed in a project venv.
- `exiftool` and `sips` (sips ships with macOS).
- The `claude` CLI, installed and logged in. It is called with no tools and no MCP servers.
- Stable Audio 3 installed alongside this repo, at
  `../stable-audio-3/optimized/mlx/sa3`, or set `SA3_DIR`, with its `.venv` and weights already
  downloaded. The render worker runs on that venv's python. Without them the bridge falls back to
  the `sa3` CLI per clip, which is slower.
- About 7.5 GB of free memory for the resident render worker (measured: about 6.7 GB between clips, up to about 7.2 GB in use while rendering a 60 s clip).
- The USB camera: a Seeed XIAO ESP32S3 Sense with the OV3660, running the partner's
  `UsbCamera.ino` firmware, plugged in with a USB-C **data** cable (see "Camera" below). Optional:
  without it the page still takes dropped photos.
- Dropped photos can be any image format macOS opens (JPEG, HEIC, PNG, TIFF, WebP, AVIF,
  RAW/DNG, ...) but must have real camera EXIF: ExposureTime, FNumber and ISO. A photo without those settings is rejected with 422.

## Run

Once, to create the venv (`.venv/`, gitignored) and install `requirements.txt` into it:

```sh
uv venv && uv pip install -r requirements.txt
```

Plug in the camera board (optional, see "Camera" below), then:

```sh
.venv/bin/python bridge/server.py
# open http://127.0.0.1:8000 in Chromium
```

The header chips show the camera (green connected, pulsing while connecting, red offline; hover
for the reason) and the audio engine (pulsing while it warms up, green when ready). Press **Space**
or **CAPTURE** to take a photo. Without the camera, drop a photo onto the viewfinder or click it to
choose one. The take cards appear once a photo is in, and the prompt of the playing take shows under them. The photo stays up while its takes play; the next **Space** brings back the live
view (the button reads **LIVE VIEW**) and the one after takes the shot. **Esc** in the live view goes back to the last photo, its takes and prompt. Clips are 30 s (`CLIP_SECONDS`).

`python3 bridge/server.py` also works, but without pyserial the camera stays offline (the page says
why) and only dropped photos work.

At start-up the server warms up for about 2.5 s: it spawns one spare Claude process per mode,
starts the render worker and renders a 2 s throwaway clip, and makes one trivial Claude call.
Uploads and captures get `409` until the log prints `[third-eye] ready`.
The first clip starts rendering as soon as the first prompt is back, and each later clip follows
one render (about 1.7 s for 7 s clips) after the one before.

Measured with 7 s clips (Sonnet, 14 warm runs over 3 photos, timed from the upload): first clip
ready at about 4.5 s and all three at about 7.9 s, compared with about 6 s and 11 s before. The
first run straight after start-up took 5.3 s and 8.7 s. With 20 s clips: about 5.7 s and 11.7 s.

The prompt files in `bridge/prompts/` are read once at start-up: restart the server after editing one.

Stop the server with Ctrl-C (or SIGTERM). That also stops the render worker and the spare Claude
processes.

From the command line:

```sh
curl -s --data-binary @photo.heic http://127.0.0.1:8000/api/runs     # -> {"id": "..."}
curl -s -X POST http://127.0.0.1:8000/api/camera/capture             # photo from the USB camera -> {"id": "..."}
curl -s http://127.0.0.1:8000/api/runs/<id>                          # poll run.json
curl -s http://127.0.0.1:8000/api/status                             # camera connected? audio warmed up?
```

## Camera

**Firmware:** the board must be running the partner's `UsbCamera/UsbCamera.ino`. To flash it,
follow "Step 1" of the README in the partner's MusicCameraKit (Arduino IDE, esp32 board package 3.x,
board XIAO_ESP32S3, PSRAM "OPI PSRAM", USB CDC On Boot "Enabled"). The kit's own scripts are not
needed: the bridge does their job.

**Plugging in:** use a USB-C **data** cable (charge-only cables show up as "Camera not found"). The
board can be plugged in before or after the server starts, and unplugged and replugged at any
time. The page's live feed comes back on its own within a few seconds.

**Location:** the kit can tag photos with a location; the bridge never does. Photos from the board
carry no GPS, so the prompts get no regional hint (dropped iPhone photos still can).

The bridge owns the camera's USB serial port (only one program can have it open, so close the
Arduino Serial Monitor and the kit's `preview.py`/`capture.py`). It finds the board by its
Espressif USB vendor id, with no settings to change; if the board is unplugged or not there yet,
it looks again every 2 s and reconnects on its own. While connected the board streams a 320x240
live preview, which the page shows from `GET /api/camera/stream` (MJPEG). Taking a photo
(`POST /api/camera/capture`) asks the board for a full 1600x1200 JPEG, adds EXIF with the kit's own
code (`bridge/camera_kit/capture.py`, copied unchanged from the kit) and then runs it exactly like
an upload. The EXIF holds the date, the camera make and model, shutter speed and ISO estimated
from the sensor's registers, and the lens's nominal f/2.0. **No location is ever written.**
If the board's readings are incomplete (e.g. it couldn't time a frame in a dim room), the bridge
writes the frame period or a nominal 1/30 s, and ISO 100, and logs that it did.

Capture replies: `202 {id}`, `409` busy, `422` the photo couldn't be used, `502` the board reported
an error or the photo arrived damaged, `503` camera offline, `504` the photo didn't arrive within
15 s. Each has a `message`. A photo that arrives after its capture timed out is dropped, not
handed to the next capture.

To develop or test without the board, run the server against a simulated one (a pty that speaks
the firmware's protocol, streaming a moving test picture):

```sh
.venv/bin/python tests/sim_server.py --port 8790
```

`kill -USR1 <pid>` unplugs the simulated board and `kill -USR2 <pid>` plugs it back in.

Each run is saved in `runs/<id>/` (gitignored). The folder holds `original.<ext>` (the untouched
upload, with full GPS), `image.jpg` (upright, metadata stripped), `exif.json` (GPS rounded to
1 dp), `descriptors.json`, `prompts.json` (per mode), `raw/*.wav`, the levelled `score|capture|express.wav`
and `run.json`.

Tests: `.venv/bin/python -m unittest discover -s tests` (no hardware needed: the camera tests use the
simulated board; under a python without pyserial they are skipped).

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8000` | Port to listen on (always bound to 127.0.0.1) |
| `CLIP_SECONDS` | `30` | Clip length in seconds. The page always uses it; `POST /api/runs?seconds=N` (2–60) can override it per run from the command line |
| `CLAUDE_MODEL` | `sonnet` | Model passed to `claude --model` |
| `CLAUDE_POOL` | `1` | Set to `0` to stop pre-spawning Claude processes (each call then starts cold) |
| `SA3_DIR` | `../stable-audio-3/optimized/mlx` | Folder that contains the `sa3` wrapper and its `.venv` |
| `SA3_WORKER` | `1` | Set to `0` to render every clip with the `sa3` CLI instead of the persistent worker |
| `SA3_STEPS` | unset (8) | Sampling steps. Fewer is faster (6 ≈ 1.3 s, 4 ≈ 0.95 s per 7 s clip) but is a quality trade-off |
| `NO_WARMUP` | unset | Set to `1` to skip the warm-up (for testing) |

## License

third-eye's own code is licensed under the [GNU Affero General Public License v3.0](LICENSE)
(AGPL-3.0): anyone who uses or modifies it, including running it as a network service, must
publish their source under the same licence. This licence applies to all versions of this
repository's own code, including commits made before the `LICENSE` file was added. Two parts carry
their own terms:

- `bridge/camera_kit/` is the camera kit's `capture.py`, copied unchanged and included with its
  author's permission. It is not covered by this repository's licence.
- `web/fonts/` holds iA Writer Quattro, under the SIL Open Font License 1.1
  (`web/fonts/iAWriterQuattro-LICENSE.md`).

Stable Audio 3 and its weights are not part of this repository; they're used under Stability AI's
own licence.
