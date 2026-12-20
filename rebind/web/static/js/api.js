// Talking to the Rebind server.

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

function detailOf(body, fallback) {
  if (!body) return fallback;
  const d = body.detail;
  if (typeof d === 'string') return d;
  if (Array.isArray(d)) return d.map((e) => e.msg || JSON.stringify(e)).join('; ');
  return fallback;
}

async function request(method, url, body) {
  const init = { method, headers: { Accept: 'application/json' } };
  if (body instanceof FormData) init.body = body;
  else if (body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(url, init);
  } catch {
    throw new ApiError('Could not reach the Rebind server. Is it still running?', 0);
  }
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw new ApiError(detailOf(data, `${res.status} ${res.statusText}`), res.status);
  return data;
}

export const api = {
  config: () => request('GET', '/api/config'),
  job: (id) => request('GET', `/api/jobs/${id}`),
  analysis: (id) => request('GET', `/api/jobs/${id}/analysis`),
  saveAnalysis: (id, edit) => request('PUT', `/api/jobs/${id}/analysis`, edit),
  build: (id, options) => request('POST', `/api/jobs/${id}/build`, options),
  remove: (id) => request('DELETE', `/api/jobs/${id}`),
  uploadCover(id, file) {
    const form = new FormData();
    form.append('file', file);
    return request('POST', `/api/jobs/${id}/cover`, form);
  },
  previewUrl(id, n, opts = {}) {
    const q = new URLSearchParams({
      theme: opts.theme || 'classic',
      drop_caps: opts.drop_caps === false ? '0' : '1',
      justify: opts.justify === false ? '0' : '1',
      v: String(opts.version ?? 0),
    });
    return `/api/jobs/${id}/preview/${n}?${q}`;
  },
  downloadUrl: (id) => `/api/jobs/${id}/download`,
};

/** Upload with progress (fetch cannot report upload progress). Resolves to {job_id}. */
export function uploadBook(file, { useAi, online }, onProgress) {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    form.append('file', file);
    form.append('use_ai', useAi ? 'true' : 'false');
    form.append('online', online ? 'true' : 'false');
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/jobs');
    xhr.responseType = 'json';
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve(xhr.response);
      else reject(new ApiError(detailOf(xhr.response, `Upload failed (${xhr.status})`), xhr.status));
    };
    xhr.onerror = () => reject(new ApiError('The upload was interrupted.', 0));
    xhr.send(form);
  });
}

const TERMINAL = new Set(['review', 'done', 'error']);

/**
 * Follow a job until it reaches review/done/error. Uses Server-Sent Events and falls back to
 * polling if the stream fails. Returns a function that stops watching.
 */
export function watchJob(id, onUpdate) {
  let stopped = false;
  let source = null;
  let pollTimer = null;

  const finish = () => {
    stopped = true;
    source?.close();
    clearTimeout(pollTimer);
  };
  const deliver = (snap) => {
    if (stopped) return;
    onUpdate(snap);
    if (TERMINAL.has(snap.status)) finish();
  };

  const poll = async () => {
    if (stopped) return;
    try {
      deliver(await api.job(id));
    } catch (err) {
      if (err.status === 404) {
        onUpdate({ status: 'error', error: 'This job no longer exists.', progress: {} });
        return finish();
      }
    }
    if (!stopped) pollTimer = setTimeout(poll, 1000);
  };

  if ('EventSource' in window) {
    source = new EventSource(`/api/jobs/${id}/events`);
    source.addEventListener('status', (e) => deliver(JSON.parse(e.data)));
    source.addEventListener('gone', () => {
      source.close();
      poll();
    });
    source.onerror = () => {
      // Stream ended or broke: switch to polling (it stops by itself at a terminal state).
      source.close();
      if (!stopped) poll();
    };
  } else {
    poll();
  }
  return finish;
}
