import { ApiError, apiFetch } from './api.js';

function jsonResponse(status, body, headers = {}) {
  return new Response(body === undefined ? '' : JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

afterEach(() => vi.unstubAllGlobals());

describe('apiFetch', () => {
  it('returns parsed JSON on success and sends JSON bodies', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(201, { lead_id: 'L1' }));
    vi.stubGlobal('fetch', fetchMock);
    const data = await apiFetch('/api/ingest', { method: 'POST', body: { raw_text: 'hi' } });
    expect(data).toEqual({ lead_id: 'L1' });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/ingest$/);
    expect(init.headers['Content-Type']).toBe('application/json');
    expect(init.body).toBe('{"raw_text":"hi"}');
  });

  it('maps the backend error envelope to ApiError', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse(400, {
          error: { code: 'INVALID_RAW_TEXT', message: 'raw_text must be a non-empty string.', details: null, request_id: 'req_1' },
        }),
      ),
    );
    const err = await apiFetch('/api/ingest', { method: 'POST', body: {} }).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 400, code: 'INVALID_RAW_TEXT', requestId: 'req_1' });
    expect(err.message).toBe('raw_text must be a non-empty string.');
  });

  it('handles non-JSON error bodies (e.g. a proxy page) gracefully', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response('<html>Bad gateway</html>', { status: 502, headers: { 'X-Request-ID': 'req_9' } })),
    );
    const err = await apiFetch('/api/health').catch((e) => e);
    expect(err).toMatchObject({ status: 502, code: 'HTTP_502', requestId: 'req_9' });
  });

  it('turns network failures into NETWORK_ERROR with status 0', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));
    const err = await apiFetch('/api/health').catch((e) => e);
    expect(err).toMatchObject({ status: 0, code: 'NETWORK_ERROR' });
  });

  it('aborts slow requests with TIMEOUT', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn((_, init) => new Promise((_, reject) => {
        init.signal.addEventListener('abort', () => reject(init.signal.reason));
      })),
    );
    const err = await apiFetch('/api/health', { timeoutMs: 10 }).catch((e) => e);
    expect(err).toMatchObject({ status: 0, code: 'TIMEOUT' });
  });
});
