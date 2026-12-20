// Screen 2: live analysis progress.

import { $, $$, setProgress, show } from './dom.js';

const ORDER = ['ingest', 'structure', 'metadata'];
let lastIndex = -1; // stages may report sub-stage names; keep the last known step

export function resetProgress(filename) {
  lastIndex = -1;
  $('#progress-file').textContent = filename || 'your book';
  for (const li of $$('#steps li')) {
    li.className = '';
    li.removeAttribute('aria-current');
    $('.step-msg', li).textContent = '';
  }
  setProgress($('#progress-bar'), 0);
  $('#progress-status').textContent = 'Waiting to start…';
  show($('#progress-error'), false);
}

export function renderProgress(snap) {
  if (snap.filename) $('#progress-file').textContent = snap.filename;
  const p = snap.progress || {};
  let current = ORDER.indexOf(p.stage);
  if (current < 0) current = lastIndex;
  else lastIndex = current;

  $$('#steps li').forEach((li, i) => {
    const done = snap.status === 'review' || i < current || (i === current && p.fraction >= 1);
    const active = !done && i === current && snap.status !== 'error';
    li.classList.toggle('done', done);
    li.classList.toggle('active', active);
    li.classList.toggle('failed', snap.status === 'error' && i === Math.max(current, 0));
    if (active) li.setAttribute('aria-current', 'step');
    else li.removeAttribute('aria-current');
    if (i === current && p.message) $('.step-msg', li).textContent = p.message;
  });

  // Overall fraction: each step is a third of the bar.
  const overall = snap.status === 'review' ? 1 : current < 0 ? 0 : (current + (p.fraction || 0)) / ORDER.length;
  setProgress($('#progress-bar'), overall);
  $('#progress-status').textContent =
    snap.status === 'queued' ? 'Waiting for a free worker…' : p.message || '';

  if (snap.status === 'error') {
    const box = $('#progress-error');
    $('.error-text', box).textContent = snap.error || 'Unknown error';
    show(box);
  }
}
