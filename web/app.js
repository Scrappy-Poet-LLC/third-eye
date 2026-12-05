'use strict';

// Fixed layout and order. No autoplay: the presenter presses play.
const MODES = ['capture', 'score', 'express'];
const POLL_MS = 250;

const $ = (id) => document.getElementById(id);
const cannedBtn = $('canned');
const fileInput = $('file');
const drop = $('drop');
const stage = $('stage');
const errorBox = $('error');
const photo = $('photo');
const players = Object.fromEntries(MODES.map((m) => [m, $('audio-' + m)]));
const notes = Object.fromEntries(MODES.map((m) => [m, $('note-' + m)]));

let runToken = 0; // bumped per run so stale polls stop

// Clip length: kept across uploads and page reloads.
const secondsInput = $('seconds');
const secondsOut = $('seconds-out');
secondsInput.value = localStorage.getItem('third-eye.seconds') || secondsInput.value;
const showSeconds = () => { secondsOut.textContent = `${secondsInput.value} s`; };
showSeconds();
secondsInput.addEventListener('input', () => {
  showSeconds();
  localStorage.setItem('third-eye.seconds', secondsInput.value);
});

function showError(msg) {
  errorBox.textContent = msg;
  errorBox.hidden = !msg;
}

function reset() {
  runToken += 1;
  showError('');
  stage.textContent = '';
  photo.hidden = true;
  photo.removeAttribute('src');
  for (const m of MODES) {
    const a = players[m];
    a.pause();
    a.removeAttribute('src');
    a.load();
    notes[m].textContent = '';
    notes[m].title = '';
  }
}

function render(id, run) {
  stage.textContent = run.stage || '';
  if (run.image && photo.hidden) {
    photo.src = `/runs/${id}/${run.image}`;
    photo.hidden = false;
  }
  const running = run.status === 'running';
  for (const m of MODES) {
    const file = run.clips && run.clips[m];
    if (file && !players[m].getAttribute('src')) players[m].src = `/runs/${id}/${file}`;
    const err = (run.errors && run.errors[m]) || '';
    const note = err ? `couldn't make this one (${err})` : (!file && running ? 'rendering…' : '');
    if (notes[m].textContent !== note) {
      notes[m].textContent = note;
      notes[m].title = err;
    }
  }
  if (run.status === 'error') showError(run.error || 'Something went wrong.');
}

async function poll(id, token) {
  while (token === runToken) {
    let run = null;
    try {
      const res = await fetch(`/api/runs/${id}`, { cache: 'no-store' });
      if (!res.ok) {
        if (token === runToken) showError(res.status === 404 ? 'Run not found.' : `Server error (${res.status}).`);
        return;
      }
      run = await res.json();
    } catch (e) {
      // transient network hiccup: try again
    }
    if (token !== runToken) return;
    if (run) {
      render(id, run);
      if (run.status === 'done' || run.status === 'error') return;
    }
    await new Promise((r) => setTimeout(r, POLL_MS));
  }
}

// The current run stays on screen until the server accepts the new one, so a rejected
// upload (409 busy, 415, 422, ...) only shows an error and never wipes what's there.
async function upload(file) {
  if (!file) return;
  const token = runToken; // a canned click during the POST supersedes this upload
  showError('');
  try {
    const res = await fetch(`/api/runs?seconds=${encodeURIComponent(secondsInput.value)}`, { method: 'POST', body: file });
    const body = await res.json().catch(() => ({}));
    if (token !== runToken) return;
    if (!res.ok) {
      showError(body.message || `Upload failed (${res.status}).`);
      return;
    }
    reset();
    poll(body.id, runToken);
  } catch (e) {
    if (token === runToken) showError('Could not reach the server.');
  }
}

cannedBtn.addEventListener('click', () => {
  reset();
  poll('canned', runToken);
});

fileInput.addEventListener('change', () => {
  upload(fileInput.files[0]);
  fileInput.value = '';
});

drop.addEventListener('dragover', (e) => {
  e.preventDefault();
  drop.classList.add('over');
});
drop.addEventListener('dragleave', () => drop.classList.remove('over'));
drop.addEventListener('drop', (e) => {
  e.preventDefault();
  drop.classList.remove('over');
  upload(e.dataTransfer.files[0]);
});

// Stop the browser opening a file dropped outside the zone.
window.addEventListener('dragover', (e) => e.preventDefault());
window.addEventListener('drop', (e) => e.preventDefault());

fetch('/api/runs/canned', { cache: 'no-store' })
  .then((res) => { cannedBtn.disabled = !res.ok; })
  .catch(() => { cannedBtn.disabled = true; });
