// Screen 1: choosing a file and the analysis options.

import { $, setProgress, show, toast } from './dom.js';
import { api, uploadBook } from './api.js';

const ACCEPTED = /\.(pdf|epub)$/i;
let maxBytes = 200 * 1024 * 1024;
let busy = false;

export async function initUpload(onUploaded) {
  const zone = $('#dropzone');
  const input = $('#file-input');

  zone.addEventListener('click', () => !busy && input.click());
  zone.addEventListener('keydown', (e) => {
    if ((e.key === 'Enter' || e.key === ' ') && !busy) {
      e.preventDefault();
      input.click();
    }
  });
  input.addEventListener('change', () => {
    if (input.files[0]) start(input.files[0], onUploaded);
    input.value = '';
  });

  for (const type of ['dragenter', 'dragover']) {
    zone.addEventListener(type, (e) => {
      e.preventDefault();
      zone.classList.add('dragging');
    });
  }
  for (const type of ['dragleave', 'drop']) {
    zone.addEventListener(type, (e) => {
      e.preventDefault();
      if (type === 'dragleave' && zone.contains(e.relatedTarget)) return;
      zone.classList.remove('dragging');
    });
  }
  zone.addEventListener('drop', (e) => {
    const file = e.dataTransfer?.files?.[0];
    if (file && !busy) start(file, onUploaded);
  });
  // Dropping a file anywhere else on the upload screen should not navigate away.
  window.addEventListener('dragover', (e) => e.preventDefault());
  window.addEventListener('drop', (e) => e.preventDefault());

  try {
    const cfg = await api.config();
    maxBytes = cfg.max_upload_mb * 1024 * 1024;
    $('#max-mb').textContent = cfg.max_upload_mb;
    if (!cfg.ai_available) {
      $('#opt-ai').checked = false;
      $('#ai-hint').textContent = 'no API key set, so chapters are found with heuristics';
    } else {
      $('#ai-hint').textContent = cfg.ai_provider;
    }
  } catch {
    /* the defaults are fine */
  }
}

async function start(file, onUploaded) {
  if (!ACCEPTED.test(file.name)) {
    toast('Please choose a .pdf or .epub file.', 'error');
    return;
  }
  if (file.size > maxBytes) {
    toast(`That file is larger than ${Math.round(maxBytes / 1048576)} MB.`, 'error');
    return;
  }
  busy = true;
  const zone = $('#dropzone');
  const box = $('.dz-uploading', zone);
  zone.classList.add('uploading');
  zone.setAttribute('aria-busy', 'true');
  $('.dz-file', box).textContent = `Uploading ${file.name}…`;
  show(box);
  setProgress($('.bar', box), 0);
  try {
    const { job_id: jobId } = await uploadBook(
      file,
      { useAi: $('#opt-ai').checked, online: $('#opt-online').checked },
      (f) => setProgress($('.bar', box), f),
    );
    onUploaded(jobId, file.name);
  } catch (err) {
    toast(err.message, 'error', 7000);
  } finally {
    busy = false;
    zone.classList.remove('uploading');
    zone.removeAttribute('aria-busy');
    show(box, false);
  }
}
