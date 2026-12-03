import { API_BASE_URL } from './config.js';

/** Error raised for any failed API call; mirrors the backend error envelope (plan §7.1). */
export class ApiError extends Error {
  constructor({ status, code, message, details = null, requestId = null }) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details;
    this.requestId = requestId;
  }
}

export const DEFAULT_TIMEOUT_MS = 20000;

// ---------------------------------------------------------------- session (M15)
// The auth layer registers how to obtain the current access token and how to react when the
// server rejects it. Only the short-lived Supabase access token is attached; the backend
// verifies it and derives the workspace from verified membership.
let session = {
  getToken: async () => null,
  refresh: async () => null,
  onUnauthorized: () => {},
  workspaceId: null,
  mode: 'customer', // 'public' (evaluation, no credentials) | 'customer' (signed in)
};

/** M15.1: in public mode every data call is anonymous; the server picks the workspace. */
export function setApiMode(mode) {
  session.mode = mode === 'public' ? 'public' : 'customer';
}

/** Evaluation build (M15.2): every request is anonymous, including account calls. */
export function setAnonymousOnly(locked) {
  session.locked = Boolean(locked);
}

export function configureSession(next) {
  session = { ...session, ...next };
}

export function setActiveWorkspace(workspaceId) {
  session.workspaceId = workspaceId || null;
}

async function authHeaders(token) {
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (token && session.workspaceId) headers['X-Workspace-Id'] = session.workspaceId;
  return headers;
}

/**
 * fetch wrapper: JSON in/out, timeout, and normalized errors.
 * Network failures and timeouts become ApiError with status 0 so callers can show a
 * "waking up / unreachable" message instead of crashing.
 */
export async function apiFetch(path, options = {}) {
  // Account calls (`authenticated`) always use the session, whatever page is open.
  const anonymous = Boolean(options.anonymous) || session.locked
    || (session.mode === 'public' && !options.authenticated);
  const token = anonymous ? null : await session.getToken();
  try {
    return await rawFetch(path, options, anonymous ? {} : await authHeaders(token));
  } catch (err) {
    // An expired access token: refresh once and retry; otherwise the session is over.
    if (!anonymous && err instanceof ApiError && err.status === 401) {
      const fresh = token ? await session.refresh() : null;
      if (fresh && fresh !== token) {
        try {
          return await rawFetch(path, options, await authHeaders(fresh));
        } catch (retryErr) {
          if (retryErr instanceof ApiError && retryErr.status === 401) session.onUnauthorized(retryErr);
          throw retryErr;
        }
      }
      session.onUnauthorized(err);
    }
    throw err;
  }
}

async function rawFetch(path, options, extraHeaders) {
  const { method = 'GET', body, headers = {}, timeoutMs = DEFAULT_TIMEOUT_MS, signal, raw = false } = options;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new DOMException('timeout', 'TimeoutError')), timeoutMs);
  const onAbort = () => controller.abort(signal.reason);
  signal?.addEventListener('abort', onAbort);

  const init = {
    method,
    headers: { Accept: 'application/json', ...extraHeaders, ...headers },
    signal: controller.signal,
  };
  if (body !== undefined) {
    if (body instanceof FormData) {
      init.body = body;
    } else {
      init.body = JSON.stringify(body);
      init.headers['Content-Type'] = 'application/json';
    }
  }

  let response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, init);
  } catch (err) {
    const timedOut = err?.name === 'TimeoutError' || controller.signal.reason?.name === 'TimeoutError';
    throw new ApiError({
      status: 0,
      code: timedOut ? 'TIMEOUT' : 'NETWORK_ERROR',
      message: timedOut ? 'The API did not respond in time.' : 'Could not reach the API.',
    });
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', onAbort);
  }

  const requestId = response.headers.get('X-Request-ID');
  if (raw && response.ok) return response;
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }

  if (!response.ok) {
    const envelope = data?.error;
    throw new ApiError({
      status: response.status,
      code: envelope?.code ?? `HTTP_${response.status}`,
      message: envelope?.message ?? `Request failed with status ${response.status}.`,
      details: envelope?.details ?? null,
      requestId: envelope?.request_id ?? requestId,
    });
  }
  return data;
}

export function getHealth(options) {
  return apiFetch('/api/health', { ...options, anonymous: true });
}

// ---------------------------------------------------------------- endpoint helpers

function withQuery(path, params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value !== undefined && value !== null && value !== '') search.set(key, String(value));
  }
  const qs = search.toString();
  return qs ? `${path}?${qs}` : path;
}

export const getOverview = (options) => apiFetch('/api/overview', options);
export const listLeads = (params, options) => apiFetch(withQuery('/api/leads', params), options);
export const getLead = (id, options) => apiFetch(`/api/leads/${encodeURIComponent(id)}`, options);
export const getTrace = (id, options) =>
  apiFetch(`/api/leads/${encodeURIComponent(id)}/trace`, options);
export const getReadiness = (options) => apiFetch('/api/ready', { ...options, anonymous: true }).catch((err) => {
  // /api/ready answers 503 with the checks in error.details; surface them as data.
  if (err instanceof ApiError && err.status === 503 && err.details) {
    return { status: 'not_ready', checks: err.details };
  }
  throw err;
});

export function ingestLead({ source, raw_text, external_id }, options = {}) {
  const body = { source, raw_text };
  if (external_id) body.external_id = external_id;
  return apiFetch('/api/ingest', {
    method: 'POST',
    body,
    headers: { 'X-Intake-Channel': 'form' },
    timeoutMs: 60000, // synchronous LLM + live enrichment; cold starts add more
    ...options,
  });
}

/** Path of the CSV export for the same filters the table uses (no pagination). */
export function exportPath(params) {
  const { page: _page, page_size: _size, ...filters } = params || {};
  return withQuery('/api/leads/export', filters);
}

/** Download the CSV with the session token (a plain link cannot send Authorization). */
export async function downloadExport(params, options = {}) {
  const response = await apiFetch(exportPath(params), { ...options, raw: true, timeoutMs: 60000 });
  const blob = await response.blob();
  const disposition = response.headers.get('Content-Disposition') || '';
  const name = /filename="?([^";]+)"?/i.exec(disposition)?.[1] || 'leads.csv';
  return { blob, name };
}

export { withQuery };

// ---------------------------------------------------------------- CSV batches (plan §7.3)

export function uploadBatch(file, options = {}) {
  const form = new FormData();
  form.append('file', file, file.name);
  return apiFetch('/api/batches', { method: 'POST', body: form, timeoutMs: 60000, ...options });
}

export const listBatches = (params, options) => apiFetch(withQuery('/api/batches', params), options);
export const getBatch = (id, options) =>
  apiFetch(`/api/batches/${encodeURIComponent(id)}`, options);

// ---------------------------------------------------------------- webhooks (plan §7.6)

export const getWebhookSettings = (options) => apiFetch('/api/settings/webhook', options);

/**
 * Save this workspace's webhook destination (workspace owner only). `url` undefined keeps the
 * saved destination (toggle only); null removes it.
 */
export function saveWebhookSettings({ url, enabled }, options = {}) {
  const body = { enabled };
  if (url !== undefined) body.url = url;
  return apiFetch('/api/settings/webhook', { method: 'PUT', body, ...options });
}

export const getWebhookAttempts = (leadId, options) =>
  apiFetch(`/api/leads/${encodeURIComponent(leadId)}/webhook/attempts`, options);

export const retryWebhook = (leadId, options = {}) =>
  apiFetch(`/api/leads/${encodeURIComponent(leadId)}/webhook/retry`, { method: 'POST', ...options });

// ---------------------------------------------------------------- human review (plan §7.5)

/** Approve or reject a NEEDS_REVIEW lead. `edited_fields` holds only the changed fields. */
export function reviewLead(leadId, { action, reviewer_label, edited_fields }, options = {}) {
  const body = { action };
  if (reviewer_label) body.reviewer_label = reviewer_label;
  if (edited_fields && Object.keys(edited_fields).length) body.edited_fields = edited_fields;
  return apiFetch(`/api/leads/${encodeURIComponent(leadId)}/review`, {
    method: 'POST',
    body,
    ...options,
  });
}

export const getReviewHistory = (leadId, options) =>
  apiFetch(`/api/leads/${encodeURIComponent(leadId)}/review-history`, options);

// ---------------------------------------------------------------- account & workspace (M15)

export const getMe = (options) => apiFetch('/api/me', { ...options, authenticated: true });
export const getWorkspace = (options) => apiFetch('/api/workspace', { ...options, authenticated: true });
export const createInvite = (options = {}) =>
  apiFetch('/api/workspace/invites', { method: 'POST', ...options, authenticated: true });
export const joinWorkspace = (code, options = {}) =>
  apiFetch('/api/workspaces/join', { method: 'POST', body: { code }, ...options, authenticated: true });
export const listIngestKeys = (options) => apiFetch('/api/workspace/ingest-keys', { ...options, authenticated: true });
export const createIngestKey = (label, options = {}) =>
  apiFetch('/api/workspace/ingest-keys', { method: 'POST', body: { label }, ...options, authenticated: true });
export const revokeIngestKey = (id, options = {}) =>
  apiFetch(`/api/workspace/ingest-keys/${encodeURIComponent(id)}/revoke`, { method: 'POST', ...options, authenticated: true });

/** Short-lived ticket for the batch SSE stream (EventSource cannot send Authorization). */
export const getStreamTicket = (batchId, options = {}) =>
  apiFetch(`/api/batches/${encodeURIComponent(batchId)}/stream-ticket`, { method: 'POST', ...options });
