// Build options, building, and the download panel.

import { $, h, plural, setProgress, show, toast } from './dom.js';
import { api, watchJob } from './api.js';

let jobId = null;
let stopWatching = null;
let hooks = {};

export function initBuild({ beforeBuild, onOptionsChange }) {
  hooks = { beforeBuild, onOptionsChange };
  const form = $('#build-form');
  form.addEventListener('change', () => hooks.onOptionsChange?.());
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    startBuild();
  });
}

export function getBuildOptions() {
  const form = $('#build-form');
  return {
    theme: form.elements.theme.value || 'classic',
    drop_caps: form.elements.drop_caps.checked,
    justify: form.elements.justify.checked,
    include_toc_page: form.elements.include_toc_page.checked,
  };
}

function setBuildOptions(opts) {
  if (!opts) return;
  const form = $('#build-form');
  for (const radio of form.querySelectorAll('input[name="theme"]')) radio.checked = radio.value === opts.theme;
  for (const key of ['drop_caps', 'justify', 'include_toc_page']) {
    if (key in opts) form.elements[key].checked = !!opts[key];
  }
}

/** Show the panel for a job that just arrived at review/done/error. */
export function showBuildState(id, snap) {
  jobId = id;
  stopWatching?.();
  setBuildOptions(snap.build_options);
  show($('#build-progress'), false);
  show($('#build-error'), false);
  $('#build-button').disabled = false;
  $('#build-button').textContent = snap.status === 'done' ? 'Rebuild EPUB' : 'Build EPUB';
  if (snap.status === 'done') renderResult(snap);
  else show($('#result'), false);
  if (snap.status === 'error' && snap.build_options) renderError(snap.error);
  if (snap.status === 'building') follow();
}

/** Called after any edit: the downloaded file no longer matches the review screen. */
export function markStale() {
  const result = $('#result');
  if (!result.hidden) {
    show(result, false);
    $('#build-button').textContent = 'Rebuild EPUB';
  }
}

async function startBuild() {
  const button = $('#build-button');
  button.disabled = true;
  show($('#result'), false);
  show($('#build-error'), false);
  try {
    const saved = await hooks.beforeBuild?.();
    if (saved === false) throw new Error('Fix the unsaved changes first.');
    await api.build(jobId, getBuildOptions());
    follow();
  } catch (err) {
    toast(err.message, 'error', 7000);
    button.disabled = false;
  }
}

function follow() {
  const box = $('#build-progress');
  show(box);
  $('#build-button').disabled = true;
  setProgress($('.bar', box), 0);
  $('.status-line', box).textContent = 'Starting…';
  stopWatching?.();
  stopWatching = watchJob(jobId, (snap) => {
    setProgress($('.bar', box), snap.progress?.fraction || 0);
    $('.status-line', box).textContent = snap.progress?.message || '';
    if (snap.status === 'done') {
      show(box, false);
      $('#build-button').disabled = false;
      $('#build-button').textContent = 'Rebuild EPUB';
      renderResult(snap);
      $('#download').focus();
    } else if (snap.status === 'error' || snap.status === 'review') {
      show(box, false);
      $('#build-button').disabled = false;
      if (snap.status === 'error') renderError(snap.error);
    }
  });
}

function renderError(message) {
  const box = $('#build-error');
  $('.error-text', box).textContent = message || 'Unknown error';
  show(box);
}

function renderResult(snap) {
  const link = $('#download');
  link.href = `${api.downloadUrl(jobId)}?t=${snap.version}`;
  $('#result-name').textContent = snap.output_name || '';
  const problems = snap.problems || [];
  const box = $('#problems');
  show(box, problems.length > 0);
  if (problems.length) {
    $('.problems-title', box).textContent =
      `The EPUB checker reported ${plural(problems.length, 'issue')}. Most readers cope fine, but here they are:`;
    $('ul', box).replaceChildren(...problems.slice(0, 50).map((p) => h('li', {}, p)));
  }
  show($('#result'));
}
