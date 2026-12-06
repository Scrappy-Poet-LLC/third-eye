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
get a short fade-out, and a placeholder web page shows them in a fixed order (capture, score, express), with no autoplay. If one mode fails, the
run still finishes with the others and notes the failure. See
`docs/spec.md` for the design.

## Prerequisites

- macOS with system `python3` (3.12+). The bridge only uses the standard library.
- `exiftool` and `sips` (sips ships with macOS).
- The `claude` CLI, installed and logged in. It is called with no tools and no MCP servers.
- Stable Audio 3 installed alongside this repo, at
  `../stable-audio-3/optimized/mlx/sa3`, or set `SA3_DIR`, with its `.venv` and weights already
  downloaded. The render worker runs on that venv's python. Without them the bridge falls back to
  the `sa3` CLI per clip, which is slower.
- About 7.5 GB of free memory for the resident render worker (measured: about 6.7 GB between clips, up to about 7.2 GB in use while rendering a 60 s clip).
- Photos must have real camera EXIF: ExposureTime, FNumber and ISO. iPhone HEIC/JPEG sent by
  AirDrop works. A photo without those settings is rejected with 422.

## Run

```sh
python3 bridge/server.py
# open http://127.0.0.1:8000
```

At start-up the server warms up for about 2.5 s: it spawns one spare Claude process per mode,
starts the render worker and renders a 2 s throwaway clip, and makes one trivial Claude call.
Uploads get `409` until the log prints `[third-eye] ready`. Drop or choose a photo on the page.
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
curl -s http://127.0.0.1:8000/api/runs/<id>                          # poll run.json
```

Each run is saved in `runs/<id>/` (gitignored). The folder holds `original.<ext>` (the untouched
upload, with full GPS), `image.jpg` (upright, metadata stripped), `exif.json` (GPS rounded to
1 dp), `descriptors.json`, `prompts.json` (per mode), `raw/*.wav`, the levelled `score|capture|express.wav`
and `run.json`.

Tests: `python3 -m unittest discover -s tests`

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8000` | Port to listen on (always bound to 127.0.0.1) |
| `CLIP_SECONDS` | `7` | Default clip length; the page's slider overrides it per run (`POST /api/runs?seconds=N`, 2–60) |
| `CLAUDE_MODEL` | `sonnet` | Model passed to `claude --model` |
| `CLAUDE_POOL` | `1` | Set to `0` to stop pre-spawning Claude processes (each call then starts cold) |
| `SA3_DIR` | `../stable-audio-3/optimized/mlx` | Folder that contains the `sa3` wrapper and its `.venv` |
| `SA3_WORKER` | `1` | Set to `0` to render every clip with the `sa3` CLI instead of the persistent worker |
| `SA3_STEPS` | unset (8) | Sampling steps. Fewer is faster (6 ≈ 1.3 s, 4 ≈ 0.95 s per 7 s clip) but is a quality trade-off |
| `NO_WARMUP` | unset | Set to `1` to skip the warm-up (for testing) |

## Canned example

The "Play canned example" button plays `demo/canned/`. It is disabled while that folder has no
`run.json`. To make one from a good run:

```sh
mkdir -p demo/canned
cp runs/<id>/{image.jpg,score.wav,capture.wav,express.wav,run.json} demo/canned/
```

Copy only those five files. Never copy `original.*` (it has full GPS), `raw/` or `exif.json`.
`run.json` still holds the original id and the descriptors, including the 1 dp location. The page
builds URLs from `canned` rather than that id, so it works unchanged.
