# third-eye — spec

Working notes for the two of us. A photo taken with a real camera goes in. Three short clips (7 s by default) come out (capture, score, express). Fixed rules turn the camera's EXIF settings into sound descriptors, Claude writes one Stable Audio prompt per mode, and SA3 Medium renders the clips locally.

## Decisions

- **Clips:** default **7 s** (the whole pitch is 3 min). `CLIP_SECONDS` sets the default; a slider on the page sets it per run (`POST /api/runs?seconds=N`, 2–60, stored in the browser). Not looping. They end with a 150 ms fade-out so they don't stop dead. Rendered **strictly one at a time** (parallel is slower on one GPU: 11.8 s vs 10.6 s for three 15 s clips), in the order their prompts arrive. Claude is told the clip length.
- **Live timing (measured):** first clip ready at about 6 s, all three at about 11 s (Sonnet, 7 s clips, warm).
- **Input:** a photo with real camera EXIF, typically an iPhone HEIC/JPEG sent by AirDrop. Confirmed: AirDrop keeps the EXIF, including GPS, for both HEIC and JPEG (both sample photos arrived that way). **No EXIF means a reject, with no fallback.** Vendor-specific fields are never relied on; optional standard fields degrade gracefully.
- **Prompts:** SA3 tag prefix plus descriptive prose, about 40–70 words (sized for 7 s). No "loop", no titles, no slot templates. Hidden in the UI and saved in the run folder.
- **Settings → descriptors:** fixed rules in code (below), not Claude's judgement.
- **GPS:** sent to Claude as a coarse location (1 dp, about 10 km) for regional flavour. Never logged or served at full precision.
- **Demo:** one canned run (photo to be chosen for contrast with the live shot) and one live AirDropped photo of the audience. Browser: Chromium.
- **UI:** a throwaway placeholder. The bridge API is what gets merged with the partner's UI later.

## Modes

| Mode | Prefix | Content | `N BPM` |
|---|---|---|---|
| capture | `TrackType: SFX` | Literal sounds of the scene: sources, actions and how often they happen, mic perspective and room | no |
| score | `TrackType: Music, VocalType: Instrumental` | Scored like a film still: genre, instruments, mood, arrangement, production | yes |
| express | `TrackType: Music, VocalType: Instrumental` | Abstract sound design of textures, contrast, light and composition | yes |

## Pipeline

```
POST /api/runs (raw bytes)
  sync:  size cap → sniff JPEG FFD8FF / HEIF ftyp → exiftool allowlist, required fields → 4xx {message}
         → busy lock, else 409 → 202 {id}
  async: normalise → map → 3 concurrent claude calls (one per mode)
         → render worker: one clip at a time, in prompt-arrival order (each then levelled, published) → done
```

- **Scheduling:** the three prompt threads put each result (or failure) on a queue as they finish. The pipeline thread is the only render worker: it takes the first prompt as soon as it arrives and renders it, and the others wait in the queue. A mode that fails (prompt or render) is recorded in `errors` and the rest carry on. The run is `done` if at least one clip was made, and `error` only if none was. The busy lock is released in `finally`.
- **State:** several threads update the run, so all changes and `run.json` writes go through one lock. Writes are atomic (temp file + `os.replace`).
- **Stage:** `imagining` while waiting for a prompt, `rendering <mode>` during a render, then `done` or `error`.

- **normalise:** `sips -s format jpeg -Z 1568`, with an explicit `-r 90/180/270` taken from Orientation (sips does **not** auto-orient). Then `exiftool -all= -tagsfromfile @ -icc_profile` to strip Orientation and GPS. Pages preview this JPEG, because Chromium can't render HEIC.
- **exif.json:** allowlisted tags only, with GPS replaced by `approx_lat`/`approx_lon`.
- **render:**
  ```
  sa3 --prompt P --dit medium --decoder same-l --seconds $CLIP_SECONDS --seed S --out <abs>/raw/<mode>.wav
  ```
  - stdin is /dev/null, and all three model flags are always passed.
  - Success means exit 0 and the file exists.
  - Seeds are random per clip and recorded.
- **level:** `gain = min(rms_target(−18 dBFS)/rms, peak_ceiling(−1 dBFS)/peak)`. Then a 150 ms linear fade-out. stdlib `wave`/`array`, and the raw files are kept.
- **Timeouts:** 45 s per Claude call (one retry on a parse or validation failure, 100 s budget per mode) and 30 s per sa3 clip.
- **Warm-up** at server start: one 2 s sa3 render plus one trivial Claude call. The first of each is cold.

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
claude -p --input-format stream-json --output-format stream-json --verbose
       --tools "" --setting-sources "" --strict-mcp-config --mcp-config '{"mcpServers":{}}'
       --no-session-persistence --disable-slash-commands --system-prompt <base.md + mode.md> --model sonnet
```

- **Instructions:** `prompts/base.md` (style, descriptor and location rules, safety, JSON-only output) with only that mode's definition (`prompts/<mode>.md`) filled in.
- **Input:** one stream-json user message containing the image (base64, encoded once per run) and that mode's descriptors plus context (and `N BPM` for score and express).
- **Verified:** init reports `tools: []` and `mcp: []`.
- **Still loaded:** 5 plugins, apparently org-managed. They're inert without tools.
- **`--bare` can't be used:** it requires an API key, and we're on OAuth.
- **Output:** `{"prompt": "..."}`, taken from the final `result` event (fences stripped).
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
GET  /api/runs/{id}     run.json
GET  /runs/{id}/{file}  image.jpg, capture.wav, score.wav, express.wav  ("canned" → demo/canned/)
```

- **run.json:**
  ```
  {id, status: running|done|error, stage, image, clips: {score|capture|express: "<file>"|null},
   order: [modes in clip-arrival order], errors: {mode: message}, error, prompts: {mode: text}, seeds,
   timings: {reading_camera, <mode>: {prompt_ready_s, render_start_s, clip_ready_s}, total}}
  ```
  `error` is set only when the whole run failed. Times are seconds from the start of the run.
  File names are relative to the run folder, so a copied folder works as-is.
- **Page:** posts the image, polls run.json every ~250 ms, and fills each `<audio>` as its clip appears. Fixed layout (capture, score, express), **no autoplay**: the presenter presses play. A slot shows "rendering…" until its clip is ready. Per-mode errors show beside that player. Canned uses the same path with id `canned`.
- **Ids:** `secrets.token_hex(6)` or `canned`. Validated by regex before any path is built.
- **Run folder:** `runs/<id>/`, gitignored.
- **Canned example:** copy a good run's image.jpg, three WAVs and run.json into `demo/canned/`. Never copy the original, raw/ or exif.json.

## Open questions
- Which canned photo?
- Do the thresholds hold up on varied photos?
