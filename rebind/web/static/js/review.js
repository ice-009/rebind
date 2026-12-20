// Screen 3: reviewing metadata, cover and structure. Every edit is saved to the server
// (debounced for typing), so the preview and a page reload always reflect what will be built.

import { $, $$, debounce, h, plural, show, toast } from './dom.js';
import { api } from './api.js';

const METHOD_TEXT = {
  ai: 'Chapters found with AI',
  heuristic: 'Chapters found with heuristics',
  source_toc: "Chapters taken from the file's own table of contents",
};
const SOURCE_TEXT = {
  openlibrary: 'Matched on Open Library',
  googlebooks: 'Matched on Google Books',
  ai: 'Guessed from the text',
  embedded: "From the file's own metadata",
  user: 'Edited by you',
};
const KIND_NAMES = {
  'about-author': 'About the author',
  titlepage: 'Title page',
  halftitle: 'Half title',
  toc: 'Printed contents',
};

const state = {
  jobId: null,
  data: null, // last analysis payload from the server
  sections: [], // [{src, kind, title, label, level, drop, ...display fields}]
  selected: 0,
  previewVersion: 0,
  getPreviewOptions: () => ({}),
  onEdited: () => {},
};

let saveChain = Promise.resolve();
let pending = 0;

// ------------------------------------------------------------------ public

export function initReview({ getPreviewOptions, onEdited }) {
  state.getPreviewOptions = getPreviewOptions;
  state.onEdited = onEdited || state.onEdited;
  const form = $('#meta-form');
  form.addEventListener('input', () => saveMetadataSoon());
  form.addEventListener('submit', (e) => e.preventDefault());
  form.addEventListener('focusout', () => saveMetadataSoon.flush());
  initCover();
}

export async function loadReview(jobId) {
  state.jobId = jobId;
  state.selected = 0;
  const data = await api.analysis(jobId);
  applyServer(data, { form: true, sections: true });
}

export function refreshPreview() {
  const iframe = $('#preview');
  const sec = state.sections[state.selected];
  if (!state.jobId || !sec) {
    iframe.removeAttribute('src');
    $('#preview-caption').textContent = '';
    return;
  }
  const url = api.previewUrl(state.jobId, state.selected, {
    ...state.getPreviewOptions(),
    version: state.previewVersion,
  });
  if (iframe.getAttribute('src') !== url) iframe.src = url;
  $('#preview-caption').textContent = [sec.label, sec.title].filter(Boolean).join(' · ');
}

/** Wait for all queued/debounced saves; resolves false if the last save failed. */
export async function flushSaves() {
  saveMetadataSoon.flush();
  saveSectionsSoon.flush();
  await saveChain;
  return !$('#save-state').classList.contains('failed');
}

export function currentMetadata() {
  return state.data?.metadata;
}

// ------------------------------------------------------------------ saving

function setSaveState(text, failed = false) {
  const el = $('#save-state');
  el.textContent = text;
  el.classList.toggle('failed', failed);
}

function queueSave(makeBody, after) {
  pending += 1;
  setSaveState('Saving…');
  saveChain = saveChain.then(async () => {
    try {
      const data = await api.saveAnalysis(state.jobId, makeBody());
      after(data);
      state.onEdited();
      setSaveState(pending > 1 ? 'Saving…' : 'All changes saved');
    } catch (err) {
      setSaveState(`Not saved: ${err.message}`, true);
      toast(err.message, 'error', 7000);
      // Re-sync with the server so the screen never shows something that will not be built.
      try {
        applyServer(await api.analysis(state.jobId), { form: false, sections: true });
      } catch {
        /* keep what we have */
      }
    } finally {
      pending -= 1;
    }
  });
  return saveChain;
}

const saveMetadataSoon = debounce(() => {
  queueSave(() => ({ metadata: readForm() }), (data) => {
    state.data = data;
    renderBadge();
    renderPlaceholder();
  });
}, 700);

function sectionsBody() {
  return {
    sections: state.sections.map((s) => ({
      src: s.src, kind: s.kind, title: s.title, label: s.label || null, level: s.level, drop: s.drop,
    })),
  };
}

// Text edits inside the chapter list: save without redrawing (the user is typing).
const saveSectionsSoon = debounce(() => {
  queueSave(sectionsBody, (data) => {
    state.data = data;
    state.previewVersion += 1;
    refreshPreview();
  });
}, 700);

// Structural edits: save now, then redraw the list from the server's answer.
function saveStructure(focus) {
  saveSectionsSoon.cancel();
  return queueSave(sectionsBody, (data) => {
    state.previewVersion += 1;
    applyServer(data, { form: false, sections: true, focus });
  });
}

// ------------------------------------------------------------------ applying server state

function applyServer(data, { form, sections, focus }) {
  state.data = data;
  if (sections) {
    state.sections = data.sections.map((s) => ({
      ...s, src: [s.index], label: s.label || '', drop: !!s.dropped,
    }));
    state.selected = Math.min(state.selected, Math.max(0, state.sections.length - 1));
    renderSections(focus);
    refreshPreview();
  }
  if (form) {
    fillForm(data.metadata);
    renderCover();
    renderCandidates();
  }
  renderBadge();
  renderNotices();
  renderPlaceholder();
}

// ------------------------------------------------------------------ metadata form

function fillForm(meta) {
  const form = $('#meta-form');
  for (const el of form.elements) {
    if (!el.name) continue;
    let v = meta[el.name];
    if (el.name === 'authors') v = (v || []).join(', ');
    el.value = v ?? '';
  }
}

function readForm() {
  const form = $('#meta-form');
  const out = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    const v = el.value.trim();
    if (el.name === 'authors') out.authors = v ? v.split(/[,;]/).map((a) => a.trim()).filter(Boolean) : [];
    else if (el.name === 'series_index') out.series_index = v === '' || Number.isNaN(Number(v)) ? null : Number(v);
    else if (el.name === 'title') out.title = v || state.data?.metadata?.title || 'Untitled';
    else out[el.name] = v || null;
  }
  return out;
}

function renderBadge() {
  const m = state.data.metadata;
  const parts = [SOURCE_TEXT[m.source] || m.source];
  if (['openlibrary', 'googlebooks'].includes(m.source) && m.confidence) {
    parts.push(`${Math.round(m.confidence * 100)}% sure`);
  }
  const badge = $('#match-badge');
  badge.textContent = parts.join(' · ');
  badge.dataset.source = m.source;
  badge.classList.toggle('unsure', ['openlibrary', 'googlebooks'].includes(m.source) && m.confidence < 0.6);
}

// ------------------------------------------------------------------ cover

function initCover() {
  const button = $('#cover-button');
  const input = $('#cover-input');
  button.addEventListener('click', () => input.click());
  input.addEventListener('change', () => {
    if (input.files[0]) uploadCover(input.files[0]);
    input.value = '';
  });
  button.addEventListener('dragover', (e) => {
    e.preventDefault();
    button.classList.add('dragging');
  });
  button.addEventListener('dragleave', () => button.classList.remove('dragging'));
  button.addEventListener('drop', (e) => {
    e.preventDefault();
    e.stopPropagation();
    button.classList.remove('dragging');
    const file = e.dataTransfer?.files?.[0];
    if (file) uploadCover(file);
  });
}

async function uploadCover(file) {
  if (!/^image\//.test(file.type)) {
    toast('Choose an image file (JPEG, PNG, WebP or GIF).', 'error');
    return;
  }
  const button = $('#cover-button');
  button.classList.add('busy');
  try {
    await flushSaves();
    const { cover_url: url } = await api.uploadCover(state.jobId, file);
    state.data.cover_url = url;
    state.data.metadata.cover_source = 'user';
    renderCover();
    state.onEdited();
    toast('Cover updated.');
  } catch (err) {
    toast(err.message, 'error', 7000);
  } finally {
    button.classList.remove('busy');
  }
}

function renderCover() {
  const img = $('#cover-img');
  const url = state.data.cover_url;
  if (url) {
    img.src = url;
    img.alt = `Cover of ${state.data.metadata.title}`;
    show(img);
    show($('#cover-placeholder'), false);
  } else {
    img.removeAttribute('src');
    show(img, false);
    show($('#cover-placeholder'));
  }
  $('#cover-button').setAttribute('aria-label', url ? 'Change the cover image' : 'Add a cover image');
}

function renderPlaceholder() {
  const m = state.data.metadata;
  $('#cover-placeholder .cp-title').textContent = m.title || 'Untitled';
  $('#cover-placeholder .cp-author').textContent = (m.authors || []).join(', ');
}

// ------------------------------------------------------------------ candidates

function renderCandidates() {
  const wrap = $('#candidates');
  const cands = state.data.candidates || [];
  wrap.replaceChildren();
  show($('#candidates-wrap'), cands.length > 0);
  const cur = state.data.metadata;
  for (const c of cands) {
    const m = c.metadata;
    const same = m.title === cur.title && (m.authors || []).join() === (cur.authors || []).join()
      && (m.isbn || '') === (cur.isbn || '');
    const year = (m.published_date || '').slice(0, 4);
    const thumb = c.cover_url
      ? h('img.chip-thumb', { src: c.cover_url, alt: '', loading: 'lazy', referrerPolicy: 'no-referrer' })
      : h('span.chip-thumb.empty', { 'aria-hidden': 'true' }, (m.title || '?').slice(0, 1));
    const chip = h('button.chip', {
      type: 'button',
      role: 'listitem',
      'aria-pressed': same ? 'true' : 'false',
      title: [m.title, m.subtitle].filter(Boolean).join(': '),
      onclick: () => chooseCandidate(c.index),
    },
    thumb,
    h('span.chip-text', {},
      h('span.chip-title', {}, m.title),
      h('span.chip-meta', {}, [(m.authors || []).join(', '), year, m.publisher].filter(Boolean).join(' · ')),
      h('span.chip-score', {}, `${SOURCE_TEXT[m.source]?.replace('Matched on ', '') || m.source} · ${Math.round((c.score || 0) * 100)}% match`)));
    wrap.append(chip);
  }
}

function chooseCandidate(index) {
  saveMetadataSoon.cancel();
  queueSave(() => ({ candidate: index }), (data) => {
    applyServer(data, { form: true, sections: false });
    toast(`Using “${data.metadata.title}”.`);
  });
}

// ------------------------------------------------------------------ notices

function renderNotices() {
  const d = state.data;
  const box = $('#notices');
  box.replaceChildren();
  const s = d.structure;
  const items = [];
  items.push(h('p.notice.method', {}, h('strong', {}, METHOD_TEXT[s.method] || s.method),
    s.drop_block_count ? ` · ${plural(s.drop_block_count, 'junk line')} (page numbers, headers, watermarks) removed` : ''));
  for (const note of s.notes || []) items.push(h('p.notice', {}, note));
  if (d.warnings?.length) {
    items.push(h('details.notice.warn', {},
      h('summary', {}, plural(d.warnings.length, 'warning'), ' while reading the file'),
      h('ul', {}, d.warnings.map((w) => h('li', {}, w)))));
  }
  box.append(...items);
  $('#source-note').textContent =
    `${d.source.name} · ${d.source.format.toUpperCase()} · ${plural(d.source.blocks, 'block')}`;
}

// ------------------------------------------------------------------ sections

function kindOptions(selected) {
  const d = state.data;
  const front = new Set(d.front_matter);
  const back = new Set(d.back_matter);
  const groups = [
    ['Front matter', d.kinds.filter((k) => front.has(k))],
    ['Body', d.kinds.filter((k) => !front.has(k) && !back.has(k))],
    ['Back matter', d.kinds.filter((k) => back.has(k))],
  ];
  return groups.map(([label, kinds]) => h('optgroup', { label },
    kinds.map((k) => h('option', { value: k, selected: k === selected }, kindName(k)))));
}

function kindName(k) {
  return KIND_NAMES[k] || k.charAt(0).toUpperCase() + k.slice(1).replace('-', ' ');
}

function iconButton(label, glyph, onclick, disabled = false) {
  return h('button.icon', { type: 'button', 'aria-label': label, title: label, disabled, onclick },
    h('span', { 'aria-hidden': 'true' }, glyph));
}

function renderSections(focus) {
  const list = $('#sections');
  list.replaceChildren(...state.sections.map(sectionRow));
  const kept = state.sections.filter((s) => !s.drop);
  const words = kept.reduce((n, s) => n + (s.word_count || 0), 0);
  $('#chapters-summary').textContent =
    `${plural(kept.length, 'section')} · about ${plural(words, 'word')}`;
  if (focus) {
    const row = list.children[Math.min(focus.pos, list.children.length - 1)];
    const target = row && ($(`[data-field="${focus.field}"]`, row) || $('input', row));
    target?.focus();
  }
}

function sectionRow(sec, pos) {
  const update = (patch) => Object.assign(state.sections[pos], patch);
  const row = h(`li.section-row.level-${sec.level}`, {
    dataset: { pos: String(pos) },
    class: [sec.drop && 'dropped', pos === state.selected && 'selected'].filter(Boolean).join(' '),
    onfocusin: () => select(pos),
    onclick: (e) => {
      if (!e.target.closest('button, input, select')) select(pos);
    },
  });

  const labelInput = h('input.sec-label', {
    value: sec.label || '',
    placeholder: 'Label',
    'aria-label': `Label for section ${pos + 1} (for example “Chapter 1”)`,
    dataset: { field: 'label' },
    oninput: (e) => {
      update({ label: e.target.value });
      saveSectionsSoon();
    },
  });
  const titleInput = h('input.sec-title', {
    value: sec.title,
    'aria-label': `Title of section ${pos + 1}`,
    dataset: { field: 'title' },
    oninput: (e) => {
      update({ title: e.target.value });
      saveSectionsSoon();
    },
    onkeydown: (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        saveSectionsSoon.flush();
        const next = row.nextElementSibling;
        $('.sec-title', next || row)?.focus();
      }
    },
  });
  const kindSelect = h('select.sec-kind', {
    'aria-label': `Kind of section ${pos + 1}`,
    dataset: { field: 'kind' },
    onchange: (e) => {
      update({ kind: e.target.value });
      saveStructure({ pos, field: 'kind' });
    },
  }, kindOptions(sec.kind));

  const include = h('label.include', { title: 'Include this section in the book' },
    h('input', {
      type: 'checkbox',
      checked: !sec.drop,
      dataset: { field: 'include' },
      onchange: (e) => {
        update({ drop: !e.target.checked });
        saveStructure({ pos, field: 'include' });
      },
    }),
    h('span', {}, 'Include'));

  const actions = h('div.sec-actions', {},
    iconButton('Move out one level', '⇤', () => {
      update({ level: Math.max(1, sec.level - 1) });
      saveStructure({ pos, field: 'outdent' });
    }, sec.level <= 1),
    iconButton('Nest one level deeper', '⇥', () => {
      update({ level: Math.min(3, sec.level + 1) });
      saveStructure({ pos, field: 'indent' });
    }, sec.level >= 3),
    iconButton('Merge into the section above', '⤒', () => mergeUp(pos), pos === 0),
    iconButton('Delete this section and its text', '✕', () => removeSection(pos)),
    include);

  const meta = h('p.sec-meta', {},
    h('span.sec-count', {}, `${plural(sec.word_count || 0, 'word')}`),
    sec.preview ? h('span.sec-preview', {}, ` · ${sec.preview}`) : '');

  row.append(
    h('div.sec-line', {}, kindSelect, labelInput),
    titleInput,
    meta,
    actions,
  );
  return row;
}

function select(pos) {
  if (state.selected === pos) return;
  state.selected = pos;
  for (const row of $$('#sections .section-row')) {
    row.classList.toggle('selected', Number(row.dataset.pos) === pos);
  }
  refreshPreview();
}

function mergeUp(pos) {
  if (pos === 0) return;
  const prev = state.sections[pos - 1];
  const cur = state.sections[pos];
  prev.src = [...prev.src, ...cur.src];
  prev.word_count = (prev.word_count || 0) + (cur.word_count || 0);
  state.sections.splice(pos, 1);
  state.selected = pos - 1;
  saveStructure({ pos: pos - 1, field: 'title' });
  toast(`Merged “${cur.title}” into “${prev.title}”.`);
}

function removeSection(pos) {
  const sec = state.sections[pos];
  if (state.sections.length <= 1) {
    toast('The book needs at least one section.', 'error');
    return;
  }
  const ok = window.confirm(
    `Delete “${sec.title}” and all of its text from the book?\n\n` +
    'To leave it out but keep the option to bring it back, untick “Include” instead.');
  if (!ok) return;
  state.sections.splice(pos, 1);
  state.selected = Math.min(pos, state.sections.length - 1);
  saveStructure({ pos: state.selected, field: 'title' });
}
