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

/**
 * fetch wrapper: JSON in/out, timeout, and normalized errors.
 * Network failures and timeouts become ApiError with status 0 so callers can show a
 * "waking up / unreachable" message instead of crashing.
 */
export async function apiFetch(path, options = {}) {
  const { method = 'GET', body, headers = {}, timeoutMs = DEFAULT_TIMEOUT_MS, signal } = options;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new DOMException('timeout', 'TimeoutError')), timeoutMs);
  const onAbort = () => controller.abort(signal.reason);
  signal?.addEventListener('abort', onAbort);

  const init = { method, headers: { Accept: 'application/json', ...headers }, signal: controller.signal };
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
  return apiFetch('/api/health', options);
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
export const getReadiness = (options) => apiFetch('/api/ready', options).catch((err) => {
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

/** Absolute URL for the CSV export of the same filters the table uses (no pagination). */
export function exportUrl(params) {
  const { page: _page, page_size: _size, ...filters } = params || {};
  return `${API_BASE_URL}${withQuery('/api/leads/export', filters)}`;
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
 * Save the webhook destination. `url` undefined keeps the saved destination (toggle only);
 * null removes it. The operator secret travels only in this request's header and is never
 * stored by this module.
 */
export function saveWebhookSettings({ url, enabled }, operatorSecret, options = {}) {
  const body = { enabled };
  if (url !== undefined) body.url = url;
  return apiFetch('/api/settings/webhook', {
    method: 'PUT',
    body,
    headers: { 'X-Operator-Secret': operatorSecret },
    ...options,
  });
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
