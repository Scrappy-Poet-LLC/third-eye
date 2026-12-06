'use strict';

// Music Camera front end. Fixed take order (capture, score, express). No autoplay: the presenter presses play.
const MODES = ['capture', 'score', 'express'];
const POLL_MS = 250;      // run.json while a run is going
const STATUS_MS = 1500;   // /api/status
const BUSY_MSG = 'Busy — wait for the current photo to finish';
const OFFLINE_MSG = 'Camera offline — drop a photo on the viewfinder instead.';

const $ = (id) => document.getElementById(id);
const layout = $('layout');
const viewfinder = $('viewfinder');
const feed = $('feed');
const shot = $('shot');
const vfMessage = $('vf-message');
const badge = $('badge');
const badgeText = $('badge-text');
const fileInput = $('file');
const captureBtn = $('capture');
const captureLabel = $('capture-label');
const messageEl = $('message');
const chipCamera = $('chip-camera');
const chipAudio = $('chip-audio');
const promptPanel = $('prompt-panel');
const promptTake = $('prompt-take');
const promptText = $('prompt-text');

// ------------------------------------------------------------------- state

let status = null;        // last /api/status body, or null if the bridge isn't answering
let statusKnown = false;  // at least one status poll has finished
let runToken = 0;         // bumped per accepted run so stale polls stop
let run = null;           // {id, token, done, source} for the run on screen
let sending = null;       // 'capture' | 'upload' while a POST is in flight
let feedLive = false;     // the live stream is open and has shown a frame
let shotLoaded = false;
let heldShot = false;     // keep the last run's photo up after it finishes, until someone asks for the camera again
let promptMode = null;    // take whose prompt is on show: the one playing, or last played
let cameraMsg = null;     // a "camera is offline/failed" message on screen, cleared when the camera is back

const cameraConnected = () => !!(status && status.camera && status.camera.connected);
// While the bridge opens the port (about 2 s) it reports "Connecting to the camera on …" as the error.
const cameraConnecting = () => !!(status && status.camera && !status.camera.connected
  && /^connecting/i.test(status.camera.error || ''));
const runActive = () => !!(run && !run.done);

// ----------------------------------------------------------------- message

function showMessage(text, isError = false) {
  messageEl.textContent = text || '';
  messageEl.classList.toggle('error', !!text && isError);
}
const showError = (text) => showMessage(text, true);

// ------------------------------------------------------------- status chips

function setChip(chip, state, title) {
  chip.dataset.state = state;
  chip.title = title;
}

function renderChips() {
  if (!status) {
    setChip(chipCamera, 'bad', 'The bridge is not answering');
    setChip(chipAudio, 'bad', 'The bridge is not answering');
    return;
  }
  const cam = status.camera || {};
  if (cam.connected) setChip(chipCamera, 'ok', `Connected${cam.port ? ` on ${cam.port}` : ''}`);
  else if (cameraConnecting()) setChip(chipCamera, 'wait', cam.error);
  else setChip(chipCamera, cam.error ? 'bad' : 'idle', cam.error || 'Camera not connected');
  if (status.audio && status.audio.ready) setChip(chipAudio, 'ok', 'Ready');
  else setChip(chipAudio, 'wait', 'Warming up');
}

async function pollStatus() {
  try {
    const res = await fetch('/api/status', { cache: 'no-store' });
    status = res.ok ? await res.json() : null;
  } catch (e) {
    status = null;
  }
  statusKnown = true;
  if (cameraConnected() && cameraMsg && messageEl.textContent === cameraMsg) showMessage('');
  renderChips();
  syncFeed();
  renderViewfinder();
  setTimeout(pollStatus, STATUS_MS);
}

// ------------------------------------------------------------- live feed

// The MJPEG stream (multipart/x-mixed-replace, one Content-Length'd JPEG per part) is read with fetch
// rather than <img src>, because an <img> gives no sign when a stream ends or stalls: it just freezes on
// the last frame. Each frame is shown in the <img> as a blob URL. The stream is (re)opened whenever the
// camera is connected and none is open, and dropped and reopened if no frame arrives for STALL_MS.
const STALL_MS = 4000;
const MAX_FRAME = 2 * 1024 * 1024;
const HEADER_END = [13, 10, 13, 10];
let feedCtrl = null;      // AbortController of the open stream
let lastFrameAt = 0;
let shownUrl = null;      // blob URL on screen
let pendingUrl = null;    // blob URL being decoded

function syncFeed() {
  if (!cameraConnected()) {
    if (feedCtrl) stopFeed();
    return;
  }
  // The board pauses the preview while it takes a full-res photo, so don't call that a stall.
  if (feedCtrl && sending !== 'capture' && performance.now() - lastFrameAt > STALL_MS) stopFeed();
  if (!feedCtrl) openFeed();
}

function stopFeed() {
  if (feedCtrl) feedCtrl.abort();
  feedCtrl = null;
  feedLive = false;
}

function openFeed() {
  const ctrl = new AbortController();
  feedCtrl = ctrl;
  feedLive = false;
  lastFrameAt = performance.now();
  readFeed(ctrl).catch(() => {}).finally(() => {
    if (feedCtrl !== ctrl) return;
    feedCtrl = null; // reopened by the next status poll
    feedLive = false;
    renderViewfinder();
  });
}

function indexOf(buf, seq, from = 0) {
  outer: for (let i = from; i <= buf.length - seq.length; i++) {
    for (let j = 0; j < seq.length; j++) if (buf[i + j] !== seq[j]) continue outer;
    return i;
  }
  return -1;
}

async function readFeed(ctrl) {
  const res = await fetch("/api/camera/stream", { cache: 'no-store', signal: ctrl.signal });
  if (!res.ok || !res.body) return;
  const reader = res.body.getReader();
  const ascii = new TextDecoder('ascii');
  let buf = new Uint8Array(0);
  for (;;) {
    const { value, done } = await reader.read();
    if (done || feedCtrl !== ctrl) return;
    const joined = new Uint8Array(buf.length + value.length);
    joined.set(buf);
    joined.set(value, buf.length);
    buf = joined;
    for (;;) { // every complete part in the buffer
      const headEnd = indexOf(buf, HEADER_END);
      if (headEnd < 0) {
        if (buf.length > 8192) return; // not a part header: give up, reconnect
        break;
      }
      const m = /content-length:\s*(\d+)/i.exec(ascii.decode(buf.subarray(0, headEnd)));
      if (!m || +m[1] > MAX_FRAME) return;
      const start = headEnd + 4;
      const len = +m[1];
      if (buf.length < start + len) break;
      showFrame(buf.slice(start, start + len));
      buf = buf.slice(start + len);
    }
  }
}

function showFrame(bytes) {
  lastFrameAt = performance.now();
  if (pendingUrl) return; // the previous frame is still decoding: skip this one
  pendingUrl = URL.createObjectURL(new Blob([bytes], { type: 'image/jpeg' }));
  feed.src = pendingUrl;
}

feed.addEventListener('load', () => {
  if (feed.src !== pendingUrl) return;
  if (shownUrl) URL.revokeObjectURL(shownUrl);
  shownUrl = pendingUrl;
  pendingUrl = null;
  if (feedCtrl && !feedLive) { feedLive = true; renderViewfinder(); }
});
feed.addEventListener('error', () => { // a damaged frame: drop it, keep the last good one
  if (feed.src !== pendingUrl) return;
  URL.revokeObjectURL(pendingUrl);
  pendingUrl = null;
  if (shownUrl) feed.src = shownUrl;
});

// -------------------------------------------------------------- viewfinder

function renderViewfinder() {
  let view;
  let text = '';
  let label = '';
  const showShot = (runActive() || heldShot) && shotLoaded;
  if (showShot) {
    view = 'captured';
    label = run.source === 'upload' ? 'Photo' : 'Captured';
  } else if (sending === 'capture') {
    view = 'capturing';
    label = 'Capturing';
    if (!feedLive) text = 'Capturing…';
  } else if (sending === 'upload') {
    view = 'sending';
    text = 'Sending photo…';
  } else if (runActive()) { // accepted, photo not loaded yet
    view = 'sending';
    label = run.source === 'upload' ? 'Photo' : 'Captured';
    text = 'Reading photo…';
  } else if (cameraConnected()) {
    view = feedLive ? 'live' : 'connecting';
    label = feedLive ? 'Live' : '';
    if (!feedLive) text = 'Connecting to camera…';
  } else if (!statusKnown) {
    view = 'connecting';
    text = 'Connecting…';
  } else if (cameraConnecting()) {
    view = 'connecting';
    text = 'Connecting to camera…';
  } else {
    view = 'offline';
    text = status ? 'Camera offline — drop a photo here' : 'Bridge offline — is the server running?';
  }
  if (viewfinder.dataset.view !== view) viewfinder.dataset.view = view;
  shot.hidden = !showShot;
  feed.hidden = showShot || !feedLive;
  vfMessage.hidden = !text;
  if (vfMessage.textContent !== text) vfMessage.textContent = text;
  badge.hidden = !label;
  if (badgeText.textContent !== label) badgeText.textContent = label;

  const blocked = !!sending || runActive();
  captureBtn.setAttribute('aria-disabled', String(blocked || !cameraConnected()));
  const btnText = heldShot && cameraConnected() ? 'Live view' : 'Capture';
  if (captureLabel.textContent !== btnText) captureLabel.textContent = btnText;

  // The viewfinder takes the shape of what it shows; with nothing to show it keeps its last shape.
  const img = showShot ? shot : (!feed.hidden ? feed : null);
  if (img && img.naturalWidth && img.naturalHeight) {
    const ar = (img.naturalWidth / img.naturalHeight).toFixed(4);
    if (layout.style.getPropertyValue('--ar') !== ar) layout.style.setProperty('--ar', ar);
  }
  // The takes only appear once a photo is in: until then the viewfinder has the stage to itself.
  const stage = runActive() || heldShot ? 'takes' : 'idle';
  if (layout.dataset.stage !== stage) {
    layout.dataset.stage = stage;
    if (stage === 'idle') for (const t of Object.values(takes)) t.audio.pause();
    else fitPrompt();
  }
}

shot.addEventListener('load', () => { shotLoaded = true; renderViewfinder(); });

// ------------------------------------------------------------------ takes

const takes = Object.fromEntries(MODES.map((mode) => {
  const el = document.querySelector(`.take[data-mode="${mode}"]`);
  const t = {
    mode,
    el,
    canvas: el.querySelector('.wave-canvas'),
    statusEl: el.querySelector('.take-status'),
    btn: el.querySelector('.play'),
    audio: new Audio(),
    url: null,
    samples: null,   // mono Float32Array once decoded
    bars: null,      // cached peaks for the current canvas width
    barsFor: 0,
    raf: 0,
  };
  t.audio.preload = 'auto';
  return [mode, t];
}));

function setTakeStatus(t, cls, text, title = '') {
  t.el.classList.remove('busy', 'failed', 'ready', 'queued');
  if (cls) t.el.classList.add(cls);
  if (t.statusEl.textContent !== text) t.statusEl.textContent = text;
  t.statusEl.title = title;
}

function clearTake(t, text) {
  t.audio.pause();
  t.audio.removeAttribute('src');
  t.audio.load();
  t.url = null;
  t.samples = null;
  t.bars = null;
  t.btn.disabled = true;
  t.btn.classList.remove('playing');
  setTakeStatus(t, text === 'Waiting for a photo' ? '' : 'busy', text);
  drawWave(t);
}

function takeState(r, mode) {
  const err = r.errors && r.errors[mode];
  if (r.clips && r.clips[mode]) return ['ready', 'Ready'];
  if (err) return ['failed', `Failed · ${err}`, err];
  if (r.stage === `rendering ${mode}`) return ['busy', 'Rendering…'];
  if (r.status !== 'running') return ['failed', 'Not made', r.error || ''];
  if (r.prompts && r.prompts[mode]) return ['queued', 'Queued…'];
  return ['busy', 'Writing prompt…'];
}

function renderRun(id, r, token) {
  if (r.prompts && run && run.token === token) { run.prompts = r.prompts; renderPrompt(); }
  if (r.image && !shot.getAttribute('src')) shot.src = `/runs/${id}/${r.image}`;
  for (const mode of MODES) {
    const t = takes[mode];
    const [cls, text, title] = takeState(r, mode);
    setTakeStatus(t, cls, text, title);
    const file = r.clips && r.clips[mode];
    if (file && !t.url) {
      t.url = `/runs/${id}/${file}`;
      t.audio.src = t.url;
      t.btn.disabled = false;
      loadWave(t, t.url, token);
    }
  }
}

// --------------------------------------------------------------- waveform

let decoder = null;
async function loadWave(t, url, token) {
  try {
    const res = await fetch(url, { cache: 'no-store' });
    if (!res.ok) return;
    const buf = await res.arrayBuffer();
    decoder = decoder || new OfflineAudioContext(1, 1, 44100);
    const audio = await decoder.decodeAudioData(buf);
    if (token !== runToken || t.url !== url) return;
    const n = audio.length;
    const mono = new Float32Array(n);
    for (let c = 0; c < audio.numberOfChannels; c++) {
      const ch = audio.getChannelData(c);
      for (let i = 0; i < n; i++) mono[i] += ch[i] / audio.numberOfChannels;
    }
    t.samples = mono;
    t.bars = null;
    drawWave(t);
  } catch (e) {
    // the dashed line stays; playback still works
  }
}

const BAR_W = 2;   // css px
const BAR_GAP = 1;

function peaks(t, count) {
  if (t.bars && t.barsFor === count) return t.bars;
  const s = t.samples;
  const out = new Float32Array(count);
  const step = s.length / count;
  let max = 0;
  for (let b = 0; b < count; b++) {
    let peak = 0;
    const end = Math.min(s.length, Math.floor((b + 1) * step));
    for (let i = Math.floor(b * step); i < end; i++) {
      const v = Math.abs(s[i]);
      if (v > peak) peak = v;
    }
    out[b] = peak;
    if (peak > max) max = peak;
  }
  // normalise to the clip's own peak; a gentle curve keeps quiet passages visible
  if (max > 0) for (let b = 0; b < count; b++) out[b] = Math.pow(out[b] / max, 0.7);
  t.bars = out;
  t.barsFor = count;
  return out;
}

function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
const COLORS = { ink: cssVar('--ink'), accent: cssVar('--accent'), line: '#8c8c87' };

function drawWave(t) {
  const c = t.canvas;
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth;
  const h = c.clientHeight;
  if (!w || !h) return;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) {
    c.width = Math.round(w * dpr);
    c.height = Math.round(h * dpr);
  }
  const ctx = c.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const mid = h / 2;

  if (!t.samples) {
    ctx.strokeStyle = COLORS.line;
    ctx.lineWidth = 1.5;
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    ctx.moveTo(0, mid);
    ctx.lineTo(w, mid);
    ctx.stroke();
    ctx.setLineDash([]);
    return;
  }

  const count = Math.max(1, Math.floor((w + BAR_GAP) / (BAR_W + BAR_GAP)));
  const bars = peaks(t, count);
  const a = t.audio;
  const progress = a.duration > 0 ? a.currentTime / a.duration : 0;
  const playedX = progress * w;
  for (let b = 0; b < count; b++) {
    const x = b * (BAR_W + BAR_GAP);
    const bh = Math.max(1.5, bars[b] * (h - 2));
    ctx.fillStyle = progress > 0 && x < playedX ? COLORS.accent : COLORS.ink;
    ctx.fillRect(x, mid - bh / 2, BAR_W, bh);
  }
  if (progress > 0 && progress < 1) {
    ctx.fillStyle = COLORS.accent;
    ctx.fillRect(Math.min(w - 1.5, playedX), 0, 1.5, h);
  }
}

function animate(t) {
  cancelAnimationFrame(t.raf);
  const step = () => {
    drawWave(t);
    if (!t.audio.paused) t.raf = requestAnimationFrame(step);
  };
  t.raf = requestAnimationFrame(step);
}

for (const t of Object.values(takes)) {
  t.btn.addEventListener('click', () => {
    if (!t.url) return;
    if (t.audio.paused) {
      for (const o of Object.values(takes)) if (o !== t) o.audio.pause();
      t.audio.play().catch(() => showError('Could not play that take.'));
    } else {
      t.audio.pause();
    }
  });
  t.audio.addEventListener('play', () => {
    t.btn.classList.add('playing');
    t.btn.setAttribute('aria-label', `Pause ${t.mode}`);
    promptMode = t.mode;
    renderPrompt();
    animate(t);
  });
  t.audio.addEventListener('pause', () => {
    t.btn.classList.remove('playing');
    t.btn.setAttribute('aria-label', `Play ${t.mode}`);
    renderPrompt();
    drawWave(t);
  });
  t.audio.addEventListener('ended', () => { t.audio.currentTime = 0; drawWave(t); });
  t.audio.addEventListener('seeked', () => drawWave(t));
  t.canvas.addEventListener('click', (e) => { // click the waveform to seek
    const a = t.audio;
    if (!t.url || !(a.duration > 0)) return;
    const r = t.canvas.getBoundingClientRect();
    a.currentTime = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)) * a.duration;
  });
  new ResizeObserver(() => drawWave(t)).observe(t.canvas);
}

// ------------------------------------------------------------------ prompt

const TAKE_NAMES = { capture: 'A · Capture', score: 'B · Score', express: 'C · Express' };

function renderPrompt() {
  const text = promptMode && run && run.prompts ? run.prompts[promptMode] : '';
  promptPanel.hidden = !text;
  if (!text) return;
  const playing = !takes[promptMode].audio.paused;
  const label = `${TAKE_NAMES[promptMode]} · ${playing ? 'Playing' : 'Paused'}`;
  if (promptTake.textContent !== label) promptTake.textContent = label;
  if (promptText.textContent !== text) promptText.textContent = text;
  promptPanel.classList.toggle('playing', playing);
  fitPrompt();
}

// The prompt is read off a projector, so its box fills the space from its top down to the bottom of the
// screen (less the layout's bottom padding) and the font is the largest size whose text fits in it.
const PROMPT_FONT = { min: 12, max: 88 };
function docTop(el) { // offsetTop chain: unaffected by the takes column's slide-in transform
  let y = 0;
  for (let e = el; e; e = e.offsetParent) y += e.offsetTop;
  return y;
}
function fitPrompt() {
  if (promptPanel.hidden || layout.dataset.stage !== 'takes' || !promptText.textContent) return;
  const padBottom = parseFloat(getComputedStyle(layout).paddingBottom) || 0;
  const avail = Math.floor(window.innerHeight - docTop(promptText) - padBottom);
  promptText.style.height = `${Math.max(60, avail)}px`;
  let lo = PROMPT_FONT.min;
  let hi = PROMPT_FONT.max;
  while (hi - lo > 0.25) {
    const mid = (lo + hi) / 2;
    promptText.style.fontSize = `${mid}px`;
    if (promptText.scrollHeight <= promptText.clientHeight) lo = mid; else hi = mid;
  }
  promptText.style.fontSize = `${Math.floor(lo * 4) / 4}px`;
}
window.addEventListener('resize', fitPrompt);
new ResizeObserver(() => fitPrompt()).observe(document.querySelector('.takes')); // column width follows the photo's shape
if (document.fonts) document.fonts.ready.then(fitPrompt);

// -------------------------------------------------------------------- runs

function startRun(id, source) {
  runToken += 1;
  run = { id, token: runToken, done: false, source };
  shotLoaded = false;
  heldShot = false;
  promptMode = null;
  shot.removeAttribute('src');
  for (const t of Object.values(takes)) clearTake(t, 'Writing prompt…');
  renderPrompt();
  showMessage('');
  renderViewfinder();
  poll(id, runToken);
}

function finishRun(token) {
  if (!run || run.token !== token) return;
  run.done = true;
  // The photo stays on screen while its takes are played, until someone asks for the camera again
  // (the first Capture press brings back the live view) or drops another photo.
  heldShot = shotLoaded;
  if (messageEl.textContent === BUSY_MSG) showMessage('');
  renderViewfinder();
}

async function poll(id, token) {
  while (token === runToken) {
    let r = null;
    try {
      const res = await fetch(`/api/runs/${encodeURIComponent(id)}`, { cache: 'no-store' });
      if (!res.ok) {
        if (token === runToken) {
          showError(res.status === 404 ? 'That run has gone missing.' : `Bridge error (${res.status}).`);
          finishRun(token);
        }
        return;
      }
      r = await res.json();
    } catch (e) {
      // transient network hiccup: try again
    }
    if (token !== runToken) return;
    if (r) {
      renderRun(id, r, token);
      if (r.status === 'done' || r.status === 'error') {
        if (r.status === 'error') showError(r.error || 'Something went wrong.');
        finishRun(token);
        return;
      }
    }
    await new Promise((res) => setTimeout(res, POLL_MS));
  }
}

const FALLBACK = {
  409: BUSY_MSG,
  413: 'That photo is too big.',
  415: "That file isn't an image this Mac can open.",
  503: OFFLINE_MSG,
  504: 'The camera took too long to answer — try again.',
};

// The current run stays on screen until the bridge accepts a new one, so a rejected request
// (409, 415, 422, 503, 504, ...) only shows an error and never wipes the takes.
async function submit(kind, url, body) {
  if (sending || runActive()) { showError(BUSY_MSG); return; }
  sending = kind;
  showMessage(kind === 'capture' ? 'Capturing…' : 'Sending photo…');
  renderViewfinder();
  try {
    const res = await fetch(url, { method: 'POST', body });
    const data = await res.json().catch(() => ({}));
    sending = null;
    if (!res.ok || !data.id) {
      const text = data.message || FALLBACK[res.status] || `Request failed (${res.status}).`;
      showError(text);
      if (kind === 'capture' && res.status >= 502) cameraMsg = text;
      return;
    }
    startRun(data.id, kind);
  } catch (e) {
    showError('Could not reach the bridge.');
  } finally {
    sending = null;
    renderViewfinder();
  }
}

function capture() {
  if (sending || runActive()) { showError(BUSY_MSG); return; }
  if (!cameraConnected()) {
    showError(status ? OFFLINE_MSG : 'The bridge is not answering.');
    cameraMsg = OFFLINE_MSG;
    return;
  }
  if (heldShot) { // first press after a run: back to the live view to frame the next shot
    heldShot = false;
    showMessage('');
    renderViewfinder();
    return;
  }
  submit('capture', '/api/camera/capture', null);
}

// Escape from the live view goes back to the photo, takes and prompt that "Live view" hid. They were only
// hidden, never cleared, so this works until a new capture or drop starts a run. Playback stays paused.
function backToShot() {
  if (sending || runActive() || heldShot || !run || !run.done || !shotLoaded) return false;
  heldShot = true;
  showMessage('');
  renderViewfinder();
  renderPrompt();
  return true;
}

function upload(file) {
  if (!file) return;
  submit('upload', '/api/runs', file);
}

// ------------------------------------------------------------------ input

captureBtn.addEventListener('click', () => capture());

let spaceHeld = false;
const isFormField = (el) => !!(el && el.closest && el.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])'));

document.addEventListener('keydown', (e) => {
  if (e.code !== 'Space' || e.metaKey || e.ctrlKey || e.altKey) return;
  if (isFormField(e.target)) return;
  e.preventDefault(); // no page scroll, and no click on a focused button
  if (e.repeat || spaceHeld) return;
  spaceHeld = true;
  captureBtn.classList.add('pressed');
  capture();
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape' || e.repeat || isFormField(e.target)) return;
  if (backToShot()) e.preventDefault();
});
document.addEventListener('keyup', (e) => {
  if (e.code !== 'Space') return;
  spaceHeld = false;
  captureBtn.classList.remove('pressed');
  if (!isFormField(e.target)) e.preventDefault();
});
window.addEventListener('blur', () => { spaceHeld = false; captureBtn.classList.remove('pressed'); });

viewfinder.addEventListener('click', () => fileInput.click());
viewfinder.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); fileInput.click(); }
});
fileInput.addEventListener('change', () => {
  upload(fileInput.files[0]);
  fileInput.value = '';
});

let dragDepth = 0;
viewfinder.addEventListener('dragenter', (e) => { e.preventDefault(); dragDepth += 1; viewfinder.classList.add('over'); });
viewfinder.addEventListener('dragover', (e) => { e.preventDefault(); e.dataTransfer.dropEffect = 'copy'; });
viewfinder.addEventListener('dragleave', () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) viewfinder.classList.remove('over');
});
viewfinder.addEventListener('drop', (e) => {
  e.preventDefault();
  dragDepth = 0;
  viewfinder.classList.remove('over');
  upload(e.dataTransfer.files[0]);
});

// Stop the browser opening a file dropped outside the viewfinder.
window.addEventListener('dragover', (e) => e.preventDefault());
window.addEventListener('drop', (e) => e.preventDefault());

// ------------------------------------------------------------------- start

for (const t of Object.values(takes)) drawWave(t);
renderViewfinder();
pollStatus();
