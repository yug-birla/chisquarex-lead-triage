// Routes fetch() calls to handlers by pathname, and records every call for assertions.
export function json(body, status = 200, headers = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', 'X-Request-ID': 'req_test', ...headers },
  });
}

export function mockApi(routes) {
  const calls = [];
  const fetchMock = vi.fn(async (input, init = {}) => {
    const url = new URL(String(input));
    calls.push({ url, init });
    for (const [pattern, handler] of Object.entries(routes)) {
      const [method, path] = pattern.includes(' ') ? pattern.split(' ') : ['GET', pattern];
      const match = path.endsWith('*') ? url.pathname.startsWith(path.slice(0, -1)) : url.pathname === path;
      if (match && (init.method || 'GET') === method) return handler(url, init);
    }
    if (url.pathname === '/api/health') return json({ status: 'ok', version: 'test' });
    return json({ error: { code: 'NOT_FOUND', message: 'Resource not found.', request_id: 'req_x' } }, 404);
  });
  vi.stubGlobal('fetch', fetchMock);
  return { calls, fetchMock };
}

export const LEAD_ID = '7c1f2a3b-4c5d-4e6f-8a9b-0c1d2e3f4a5b';

export function leadSummary(overrides = {}) {
  return {
    lead_id: LEAD_ID, status: 'AUTO_QUALIFIED', processing_status: 'COMPLETED',
    webhook_status: 'PENDING', source: 'email', external_id: null, contact_name: 'Rohan',
    email: 'rohan@acmelogistics.io', company_name: 'Acme Logistics',
    company_domain: 'acmelogistics.io', intent: 'SALES', urgency: 'HIGH', budget: '$8k',
    summary: 'Wants invoice automation.', confidence_score: 0.92, domain_valid: true,
    is_free_email: false, website_live: true, website_status_code: 200,
    website_title: 'Acme Logistics', routing_reason: 'AUTO_QUALIFIED: intent SALES.',
    duplicate_count: 0, reviewed: false, created_at: '2026-12-02T10:00:00+00:00',
    updated_at: '2026-12-02T10:00:05+00:00', ...overrides,
  };
}
