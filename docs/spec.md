# third-eye — spec

Working notes for the two of us. A photo taken with a real camera goes in. Three clips (30 s by default) come out (capture, score, express). Fixed rules turn the camera's EXIF settings into sound descriptors, Claude writes one Stable Audio prompt per mode, and SA3 Medium renders the clips locally.

## Decisions

- **Clips:** default **30 s** (longer compositions; the presenter stops playback early if needed). `CLIP_SECONDS` sets it; the page has no length control (`POST /api/runs?seconds=N`, 2–60, still works from the command line). Not looping. They end with a 150 ms fade-out so they don't stop dead. Rendered **strictly one at a time** (parallel is slower on one GPU: 11.8 s vs 10.6 s for three 15 s clips), in the order their prompts arrive. Claude is told the clip length (in the user message).
- **Live timing at 30 s (measured, simulated camera, warm):** first clip about 6.4–7.3 s, all three about 14–15 s.
- **Live timing (measured, 7 s clips, Sonnet, warm, polled from the client):** first prompt about 2.7 s, first clip about 4.5 s, all three about 7.9 s (medians of 14 runs; ranges 4.3–5.6 s and 7.6–9.0 s). 20 s clips: first about 5.7 s, all about 11.7 s. The first run straight after start-up: 5.3 s and 8.7 s. Before the persistent worker and the Claude spares it was about 6 s and 11 s.
- **Latency budget, first clip (7 s):** upload and EXIF check about 0.15 s, normalise and map about 0.4 s, Claude about 2.2 s, render about 1.7 s. Claude is now the largest part.
- **Camera (live demo):** a Seeed XIAO ESP32S3 Sense + OV3660 on USB running the partner's `UsbCamera.ino`. The bridge owns its serial port (`bridge/camera.py`): auto-discovery by Espressif VID 0x303A, 2 s boot wait, `s`, `p` → `PONG ok`, `v` (live 320x240 preview), and `c` → `IMG` 1600x1200 JPEG with sensor readings. EXIF is added with the kit's own `add_exif`/`exposure_from_sensor` (vendored unchanged in `bridge/camera_kit/`), **with no location**. The photo then goes through `accept()` like an upload. Unplug/replug is handled (retry every 2 s). Dropped photos still work.
- **Input:** a photo from the USB camera (EXIF written by the kit's code from the sensor registers: shutter, ISO, nominal f/2.0, no GPS), or a dropped photo with real camera EXIF in any format macOS decodes (JPEG, HEIC, PNG, TIFF, WebP, AVIF, RAW/DNG, ...), e.g. an iPhone HEIC/JPEG. Confirmed: AirDrop keeps the EXIF, including GPS, for both HEIC and JPEG (both sample photos arrived that way). **No EXIF means a reject, with no fallback.** Vendor-specific fields are never relied on; optional standard fields degrade gracefully.
- **Prompts:** SA3 tag prefix plus descriptive prose, about 40–70 words (sized for 7 s). No "loop", no titles, no slot templates. Hidden in the UI and saved in the run folder.
- **Settings → descriptors:** fixed rules in code (below), not Claude's judgement.
- **GPS:** sent to Claude as a coarse location (1 dp, about 10 km) for regional flavour. Never logged or served at full precision.
- **Demo:** live photos of the audience from the USB camera; drag-and-drop onto the viewfinder as the fallback. Browser: Chromium.
- **UI:** follows the partner's slide mockup, minus the caption panel, KEEP buttons, export and mixing footer. Header chips for camera and audio (`/api/status`, every 1.5 s); a viewfinder shaped to whatever it shows (live feed or photo) and as large as the screen allows, with the live feed, which is also the drop target. Until a photo is in, the viewfinder and CAPTURE are alone and centred; the take cards appear beside it once a capture or drop is accepted, and a "03 · Prompt" panel under them shows the prompt of the take playing (or last played). A run's photo stays up after it finishes (so it's visible while its takes play) until another photo is dropped or someone presses CAPTURE, whose first press brings back the live view and second press takes the shot. Escape in that live view restores the hidden photo, takes and prompt (playback stays paused) until a new run starts; CAPTURE / Space; a small CAPTURE button (Space; no on-screen hotkey label); all text in iA Writer Quattro (bundled in `web/fonts`, OFL), medium weight and up; three take cards (A capture, B score, C express) with static descriptions, a waveform and play/pause.

## Modes

| Mode | Prefix | Content | `N BPM` |
|---|---|---|---|
| capture | `TrackType: SFX` | Literal sounds of the scene: sources, actions and how often they happen, mic perspective and room | no |
| score | `TrackType: Music, VocalType: Instrumental` | Scored like a film still: genre, instruments, mood, arrangement, production | yes |
| express | `TrackType: Music, VocalType: Instrumental` | Abstract sound design of textures, contrast, light and composition | yes |

## Pipeline

```
POST /api/runs (raw bytes)
  sync:  size cap → decodable by sips (any format macOS reads; content, not name) → exiftool allowlist, required fields → 4xx {message}
         → busy lock, else 409 → 202 {id}
  async: normalise → map → 3 concurrent claude calls (one per mode)
         → render worker: one clip at a time, in prompt-arrival order (each then levelled, published) → done
```

- **Scheduling:** the three prompt threads put each result (or failure) on a queue as they finish. The pipeline thread is the only render worker: it takes the first prompt as soon as it arrives and renders it, and the others wait in the queue. A mode that fails (prompt or render) is recorded in `errors` and the rest carry on. The run is `done` if at least one clip was made, and `error` only if none was. The busy lock is released in `finally`.
- **State:** several threads update the run, so all changes and `run.json` writes go through one lock. Writes are atomic (temp file + `os.replace`).
- **Stage:** `imagining` while waiting for a prompt, `rendering <mode>` during a render, then `done` or `error`.

- **normalise:** `sips -s format jpeg -Z 1568`, with an explicit `-r 90/180/270` taken from Orientation (sips does **not** auto-orient). Then `exiftool -all= -tagsfromfile @ -icc_profile` to strip Orientation and GPS. Pages preview this JPEG, because Chromium can't render HEIC.
- **exif.json:** allowlisted tags only, with GPS replaced by `approx_lat`/`approx_lon`.
- **render:** a persistent worker (`bridge/sa3_worker.py`, run with the sa3 venv's python) keeps T5Gemma, DiT medium (fp16) and the SAME-L decoder (fp32) loaded, so a clip pays only for encode, sample and decode: about 1.7 s for 7 s and 3.0 s for 20 s, against about 3.1 s and more through the CLI. It imports sa3's own code read-only and repeats `sa3_mlx.main()`'s text-to-audio steps; for the same prompt, length and seed its WAV is byte-identical to the CLI's.
  - Protocol: JSON lines on stdin/stdout, one request at a time. EOF on stdin ends the worker.
  - Fallback, unchanged from before: the CLI, run as an argument list with stdin /dev/null and all three model flags:
    ```
    sa3 --prompt P --dit medium --decoder same-l --seconds $CLIP_SECONDS --seed S --out <abs>/raw/<mode>.wav
    ```
    It is used when the worker isn't running or crashes or replies with an error; a lost worker is restarted in the background (at most 3 times per 5 min). A worker that **times out** is killed and that clip fails, with no CLI retry.
  - Success means the WAV exists with frames (and, for the CLI, exit 0).
  - Seeds are random per clip and recorded. Steps stay at sa3's default of 8 (`SA3_STEPS` overrides; fewer is faster but a quality trade-off).
  - Memory: the resident worker holds about 6.7 GB between clips: 5.2 GB of models plus MLX's buffer cache, which it caps at 1.5 GB (`mx.set_cache_limit`; uncapped, the cache grew with every new clip length to 7–9 GB). In use while rendering peaks at about 6.4 GB for 7 s clips and 7.2 GB for 60 s. The cap costs no render time. `ps` RSS under-reports all of this.
- **level:** `gain = min(rms_target(−18 dBFS)/rms, peak_ceiling(−1 dBFS)/peak)`. Then a 150 ms linear fade-out. stdlib `wave`/`array`, and the raw files are kept.
- **Timeouts:** 45 s per Claude call (one retry on a parse or validation failure, 100 s budget per mode) and 30 s per sa3 clip.
- **Warm-up** at server start (about 2–2.5 s, holds the busy lock): spawn the Claude spares, then in parallel start the sa3 worker and render a 2 s throwaway clip, and make one trivial cold Claude call.
- **Shutdown** (Ctrl-C, SIGTERM or SIGHUP): kills the Claude spares and any call in flight, the sa3 worker and any CLI render in flight; nothing is restarted. If the server dies outright, spares and the worker exit on their own when their stdin closes.

## Settings → descriptors (`exif_map.py`, pure and tested)

**Required:** `ExposureTime`, `FNumber`, `ISO` (> 0).
**Optional:** `LightValue` (computed as `log2(N²/t) − log2(ISO/100)` if absent), `FocalLength`, `FocalLengthIn35mmFormat`, `DateTimeOriginal`, `Flash`, `Orientation`, `GPSLatitude`/`GPSLongitude`.

All bands are half-open. Output is keyed by mode.

| Rule | Bands | Modes |
|---|---|---|
| Shutter → BPM | `round(68 + 11.27·(log2(1/t) − 5.04))`, clamped to [60, 140]. 1/33 → 68, 1/632 → 116. | score, express |
| BPM → transients | <72 soft, smeared · <88 relaxed, rounded · <104 steady, natural · <120 brisk, crisp · ≥120 tight, staccato | all |
| ISO → grain | <100 pristine · <400 clean, faint room noise · <1600 subtle tape hiss, warm grain · ≥1600 gritty saturation, crackle | all |
| LV → light | <3 night · <5 dusk, dim · <7 lamplit interior · <10 bright interior or overcast · <13 clear daylight · ≥13 blazing sun | all |
| LV → mood | <3 hushed, nocturnal · <5 subdued, wistful · <7 warm, intimate · <10 open, easy · <13 bright, lively · ≥13 vivid, sparkling | score, express |
| Equivalent aperture `FNumber × FL35/FL` (raw FNumber if focal data is missing) → depth | <4 dry close-mic'd, veiled background · <11 balanced · ≥11 deep focus, distant detail | capture, express |
| FL35 → stereo width | <20 very wide · <35 wide · <70 natural · ≥70 narrow, centred | capture, express |
| Local hour → time of day | dawn / morning / afternoon / evening / night | capture, score |
| Flash `(int(Flash) & 1) == 1` → "sudden, flat, harsh accent" | iPhones always write 16 (not fired) | express |

The thresholds are a first guess, to be calibrated by ear on a handful of varied photos. A typical indoor audience shot lands mid-range, so the bands are finer there.

## Claude step (measured)

One call **per mode**, all three concurrent. Each is **isolated**, because image text is untrusted and the default CLI loads a broad user allow list:

```
claude -p --input-format stream-json --output-format stream-json --verbose --include-partial-messages
       --tools "" --setting-sources "" --strict-mcp-config --mcp-config '{"mcpServers":{}}'
       --no-session-persistence --disable-slash-commands --model sonnet --system-prompt <base.md + mode.md>
```

- **Instructions:** `prompts/base.md` (style, descriptor and location rules, safety, JSON-only output) with only that mode's definition (`prompts/<mode>.md`) filled in. Static per mode: nothing run-specific is in it. Read once per server process and cached, so calls always match the spares; **edit a prompt file, then restart the server**.
- **Input:** one stream-json user message containing the image (base64, encoded once per run), the clip length, and that mode's descriptors plus context (and `"bpm": "N BPM"` for score and express).
- **Spares:** the CLI start-up is paid before the photo arrives. One spare `claude -p` per mode waits on stdin in its own empty temp folder. A call writes its message to the spare, closes stdin and reads the stream. Each process serves exactly one message and is then killed, so isolation is unchanged. A replacement is spawned after each call finishes; a background check replaces dead spares and ones older than 10 min. With no spare ready, a call spawns cold. `CLAUDE_POOL=0` turns it off.
- **Early return:** on the pooled path the call returns as soon as the streamed text deltas form a complete JSON object, without waiting for the `result` event (`cost_usd` is then null in prompts.json). Measured with three concurrent calls: first prompt 2.27 s vs 3.80 s cold.
- **Verified:** init reports `tools: []` and `mcp: []`.
- **Still loaded:** 5 plugins, apparently org-managed. They're inert without tools.
- **`--bare` can't be used:** it requires an API key, and we're on OAuth.
- **Output:** `{"prompt": "..."}`, from the streamed text or the final `result` event (fences stripped).
- **Validation (per mode):**
  - Prefix present, 30–140 words, no "loop".
  - The exact token `N BPM` in score and express (`\bN BPM\b`, so 168 BPM doesn't pass for 68).
  - No coordinates: neither the location label nor either number on its own.
  - No URLs, paths or token-like strings.
  - One retry on failure, within the deadline.

**Latency on the London photo, single isolated call for all three prompts (before the per-mode split):**

| Model | Wall time | Cost per call | Notes |
|---|---|---|---|
| Opus (default) | 8.7 s ×2 | $0.014–0.038 | Good prompts |
| Sonnet | 6.5 s | $0.018 | |
| Haiku | 11–11.6 s | $0.002 | Slower, and pasted descriptors verbatim, coordinates included |

The instructions must say that the location is context for regional flavour and never to be quoted.

**Model: Sonnet** (`--model sonnet`; decided).

## Bridge API

Python stdlib `ThreadingHTTPServer` on **127.0.0.1:8000**. It serves `web/` and the run folders.

```
POST /api/runs          raw image bytes → 202 {id} | 409 busy | 4xx {message}
POST /api/camera/capture  (empty body) USB camera photo → as POST /api/runs | 502 board error | 503 offline | 504 timed out
GET  /api/camera/stream   MJPEG live preview (multipart/x-mixed-replace; boundary=frame) | 503 offline
GET  /api/status          {"camera": {"connected", "port", "error"}, "audio": {"ready"}}   (no-store; poll it)
GET  /api/runs/{id}     run.json
GET  /runs/{id}/{file}  image.jpg, capture.wav, score.wav, express.wav  ("canned" → demo/canned/, unused by the page)
```

- **run.json:**
  ```
  {id, status: running|done|error, stage, image, clips: {score|capture|express: "<file>"|null},
   order: [modes in clip-arrival order], errors: {mode: message}, error, prompts: {mode: text}, seeds,
   timings: {reading_camera, <mode>: {prompt_ready_s, render_start_s, clip_ready_s}, total}}
  ```
  `error` is set only when the whole run failed. Times are seconds from the start of the run.
  File names are relative to the run folder, so a copied folder works as-is.
- **Page:** posts the capture or the dropped file, polls run.json every ~250 ms, and fills each take as its clip appears (status line, then the decoded waveform). **No autoplay**: the presenter presses play. Per-mode errors show on that take. A rejected request only shows its `message`; the takes on screen are cleared only once a new run is accepted (202). The live feed is read with `fetch()` and split by each part's `Content-Length` (an `<img src>` gives no signal when the stream ends or stalls); it is reopened on the next status poll after a disconnect or 4 s without a frame (not while a photo is being taken).
- **Ids:** `secrets.token_hex(6)` or `canned`. Validated by regex before any path is built.
- **Run folder:** `runs/<id>/`, gitignored.

## Open questions
- Is the firmware's exposure reading (exp16/vts/frame_us) good on the real board? Where it is unusable (`frame_us` 0, a -1 register, exposure > 1.1 frames) the bridge writes the frame period or 1/30 s and ISO 100 (logged), so captures aren't rejected, but the EXIF is then only nominal.
- Do the thresholds hold up on varied photos?
