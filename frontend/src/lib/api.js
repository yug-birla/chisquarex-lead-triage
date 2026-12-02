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
