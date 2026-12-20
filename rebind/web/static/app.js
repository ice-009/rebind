// Rebind front end: wires the three screens together. No framework, no build step.

import { $, $$, show, toast } from './js/dom.js';
import { api, watchJob } from './js/api.js';
import { initUpload } from './js/upload.js';
import { renderProgress, resetProgress } from './js/progress.js';
import { flushSaves, initReview, loadReview, refreshPreview } from './js/review.js';
import { getBuildOptions, initBuild, markStale, showBuildState } from './js/build.js';

let jobId = null;
let stopWatching = null;

function showView(name, focus = true) {
  for (const view of $$('.view')) show(view, view.id === `view-${name}`);
  show($('#start-over'), name !== 'upload');
  document.body.dataset.view = name;
  if (!focus) return;
  const heading = $(`#view-${name} h1`);
  heading?.setAttribute('tabindex', '-1');
  heading?.focus({ preventScroll: true });
  window.scrollTo({ top: 0 });
}

function setHash(id) {
  history.replaceState(null, '', id ? `#job=${id}` : location.pathname);
}

function jobFromHash() {
  const m = /job=([a-f0-9]+)/.exec(location.hash);
  return m ? m[1] : null;
}

// ------------------------------------------------------------------ flow

function startOver() {
  stopWatching?.();
  jobId = null;
  setHash(null);
  showView('upload');
}

function followAnalysis(id, filename) {
  jobId = id;
  setHash(id);
  resetProgress(filename);
  showView('progress');
  stopWatching?.();
  stopWatching = watchJob(id, (snap) => {
    renderProgress(snap);
    if (snap.status === 'review' || snap.status === 'done') openReview(id, snap);
  });
}

async function openReview(id, snap) {
  showBuildState(id, snap); // first, so the preview uses the saved build options
  try {
    await loadReview(id);
  } catch (err) {
    toast(err.message, 'error', 8000);
    return;
  }
  showView('review');
}

async function resume(id) {
  try {
    const snap = await api.job(id);
    if (['queued', 'analyzing'].includes(snap.status)) followAnalysis(id, snap.filename);
    else if (snap.status === 'error' && !snap.build_options) {
      followAnalysis(id, snap.filename);
    } else {
      jobId = id;
      await openReview(id, snap);
    }
  } catch {
    toast('That job has expired. Start with a new file.', 'info');
    startOver();
  }
}

// ------------------------------------------------------------------ boot

function boot() {
  initUpload(followAnalysis);
  initReview({
    getPreviewOptions: getBuildOptions,
    onEdited: markStale,
  });
  initBuild({
    beforeBuild: flushSaves,
    onOptionsChange: refreshPreview,
  });
  $('#start-over').addEventListener('click', startOver);
  $('#progress-error [data-action="restart"]').addEventListener('click', startOver);

  const id = jobFromHash();
  if (id) resume(id);
  else showView('upload', false);
}

boot();
