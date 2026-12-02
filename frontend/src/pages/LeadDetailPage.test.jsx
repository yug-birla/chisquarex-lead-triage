import { fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import LeadDetailPage from './LeadDetailPage.jsx';
import { LEAD_ID, json, leadSummary, mockApi } from '../test/mockApi.js';

const EXTRACTION = {
  contact_name: 'Rohan', email: 'rohan@acmelogistics.io', company_name: 'Acme Logistics',
  company_domain: 'acmelogistics.io', intent: 'SALES', urgency: 'HIGH', budget: '$8k',
  summary: 'Wants invoice automation.', confidence_score: 0.92, missing_fields: [],
};

const DETAIL = {
  ...leadSummary(),
  raw_text: '<script>alert("x")</script> Hi, I am Rohan',
  channel: 'API',
  submission_count: 2,
  extracted: EXTRACTION,
  original_extraction: EXTRACTION,
  reviewed: false,
  enrichment: { domain_valid: true, is_free_email: false, website_live: true, website_status_code: 200, website_title: 'Acme Logistics', enrichment_errors: [] },
  enrichment_checks: [
    { check_type: 'EMAIL_DOMAIN', status: 'OK', target: 'acmelogistics.io', domain_valid: true, is_free_email: false, mx_hosts: ['mx.acmelogistics.io'], errors: [], duration_ms: 40 },
    { check_type: 'WEBSITE', status: 'OK', target: 'acmelogistics.io', website_live: true, website_status_code: 200, website_title: 'Acme Logistics', final_url: 'https://acmelogistics.io/', errors: [], duration_ms: 300 },
  ],
  routing_rules: [
    { rule: 'T0_EXTRACTION_FALLBACK', passed: false, detail: 'extraction outcome VALID' },
    { rule: 'T1_SPAM', passed: false, detail: 'intent SALES' },
    { rule: 'T3_CONFIDENCE', passed: true, detail: 'confidence 0.92 >= 0.75' },
    { rule: 'T3_WEBSITE_VERIFIED', passed: false, detail: 'site not live' },
  ],
  processing: { pipeline_run_id: 'r1', trigger: 'INGEST', run_status: 'COMPLETED', stage: 'DONE', started_at: '2026-12-02T10:00:00+00:00', finished_at: '2026-12-02T10:00:05+00:00', error_code: null, extraction_outcome: 'VALID', provider: 'gemini', model: 'gemini-3.5-flash-lite', normalizations: [], validation_errors: [] },
  latest_delivery: null,
};

const TRACE = {
  submissions: [{ id: 's1', channel: 'API', is_duplicate: false, received_at: '2026-12-02T10:00:00+00:00' }],
  timeline: [
    { at: '2026-12-02T10:00:00+00:00', stage: 'intake', status: 'completed', title: 'Submission received via the API', detail: 'source email' },
    { at: '2026-12-02T10:00:03+00:00', stage: 'llm', status: 'failed', title: 'LLM call 1: gemini', detail: 'timeout', provider: 'gemini', model: 'gemini-3.5-flash-lite' },
    { at: '2026-12-02T10:00:05+00:00', stage: 'triage', status: 'completed', title: 'Deterministic triage: AUTO_QUALIFIED', detail: null },
    { at: '2026-12-02T10:00:05+00:00', stage: 'webhook', status: 'pending', title: 'Webhook delivery queued (lead.qualified)', detail: 'No delivery attempt has been made yet.' },
  ],
};

function renderDetail(search = '') {
  return render(
    <MemoryRouter initialEntries={[`/leads/${LEAD_ID}${search}`]}>
      <Routes><Route path="/leads/:leadId" element={<LeadDetailPage />} /></Routes>
    </MemoryRouter>,
  );
}

afterEach(() => vi.unstubAllGlobals());

describe('LeadDetailPage', () => {
  it('shows identity, final and original extraction, verification and routing', async () => {
    mockApi({ [`/api/leads/${LEAD_ID}`]: () => json(DETAIL) });
    renderDetail();
    expect(await screen.findByRole('heading', { level: 1 })).toHaveTextContent('LD-7C1F2A');
    expect(screen.getAllByText('Auto-qualified').length).toBeGreaterThan(0);
    expect(screen.getByRole('heading', { name: 'Lead fields' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Original AI extraction' })).toBeInTheDocument();
    expect(screen.getByText('mx.acmelogistics.io')).toBeInTheDocument();
    expect(screen.getByText('gemini / gemini-3.5-flash-lite')).toBeInTheDocument();
    expect(screen.getByText('No rejection or fallback rule applied')).toBeInTheDocument();
    const rules = screen.getByRole('list', { name: 'Rules evaluated' });
    expect(within(rules).getByText(/Not met:/)).toBeInTheDocument();
  });

  it('marks verification answers as favourable or not', async () => {
    mockApi({ [`/api/leads/${LEAD_ID}`]: () => json(DETAIL) });
    renderDetail();
    const mx = (await screen.findByText('DNS/MX valid')).nextElementSibling;
    expect(mx.querySelector('.bool')).toHaveAttribute('data-good', 'true');
    const free = screen.getByText('Free provider').nextElementSibling;
    expect(free).toHaveTextContent('No');
    expect(free.querySelector('.bool')).toHaveAttribute('data-good', 'true');
  });

  it('renders the raw message as text, never as HTML', async () => {
    mockApi({ [`/api/leads/${LEAD_ID}`]: () => json(DETAIL) });
    const { container } = renderDetail();
    expect(await screen.findByText(/<script>alert\("x"\)<\/script> Hi, I am Rohan/)).toBeInTheDocument();
    expect(container.querySelector('script')).toBeNull();
  });

  it('shows the execution trace in the server order with honest statuses', async () => {
    mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(DETAIL),
      [`/api/leads/${LEAD_ID}/trace`]: () => json(TRACE),
    });
    renderDetail();
    fireEvent.click(await screen.findByRole('tab', { name: 'Execution trace' }));
    const items = await screen.findAllByRole('listitem');
    const timeline = items.filter((li) => li.classList.contains('timeline-item'));
    expect(timeline.map((li) => li.dataset.status)).toEqual(['completed', 'failed', 'completed', 'pending']);
    expect(timeline[0]).toHaveTextContent('Submission received via the API');
    expect(timeline[3]).toHaveTextContent('Webhook delivery queued');
    expect(timeline[1]).toHaveTextContent('gemini / gemini-3.5-flash-lite');
  });

  it('explains a missing lead', async () => {
    mockApi({});
    renderDetail();
    expect(await screen.findByText('No lead exists with this ID')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Back to leads/ })).toHaveAttribute('href', '/leads');
  });
});

// ---------------------------------------------------------------- webhook delivery (M12)

const DELIVERY_ID = 'd0e1f2a3-0000-4000-8000-0000000000aa';

function attempt(no, overrides = {}) {
  return {
    attempt_no: no, trigger: 'AUTO', destination_redacted: 'https://webhook.site/…1234',
    adapter: 'generic', status_code: 200, response_excerpt: '{"ok":true}', error_code: null,
    error_message: null, duration_ms: 120, started_at: `2026-12-02T10:0${no}:00+00:00`, ...overrides,
  };
}

function deliveries(status, attempts, overrides = {}) {
  return {
    lead_id: LEAD_ID,
    webhook_status: status,
    deliveries: attempts === null ? [] : [{
      delivery: {
        id: DELIVERY_ID, event_type: 'lead.qualified', status, attempt_count: attempts.length,
        next_attempt_at: null, last_status_code: attempts[0]?.status_code ?? null,
        last_error_code: attempts[0]?.error_code ?? null, created_at: '2026-12-02T10:00:05+00:00',
        delivered_at: status === 'DELIVERED' ? '2026-12-02T10:01:00+00:00' : null,
        attempt_in_progress: status === 'PENDING', retry_allowed: status === 'FAILED', ...overrides,
      },
      attempts,
    }],
  };
}

function setupDelivery(body, routes = {}) {
  const detail = { ...DETAIL, webhook_status: body.webhook_status };
  const api = mockApi({
    [`/api/leads/${LEAD_ID}`]: () => json(detail),
    [`/api/leads/${LEAD_ID}/webhook/attempts`]: () => json(body),
    ...routes,
  });
  renderDetail();
  return api;
}

const deliveryPanel = async () =>
  (await screen.findByRole('heading', { name: 'Webhook delivery' })).closest('section');

describe('LeadDetailPage: webhook delivery', () => {
  it('shows a pending delivery as pending, never as delivered, with no retry button', async () => {
    setupDelivery(deliveries('PENDING', [attempt(1, { status_code: 503, error_code: 'HTTP_503', error_message: 'HTTP 503 from destination', response_excerpt: null })], { next_attempt_at: '2099-01-01T00:00:00+00:00' }));
    const panel = await deliveryPanel();
    expect(await within(panel).findByText('Delivery pending')).toBeInTheDocument();
    expect(within(panel).getByText(/Not delivered yet\. Next attempt/)).toBeInTheDocument();
    expect(within(panel).queryByText('Delivered')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('button', { name: 'Retry delivery' })).not.toBeInTheDocument();
    expect(within(panel).getByText('HTTP 503')).toBeInTheDocument();
  });

  it('shows a delivered webhook with destination, format and the 2xx attempt', async () => {
    setupDelivery(deliveries('DELIVERED', [attempt(1)]));
    const panel = await deliveryPanel();
    expect(await within(panel).findByText('Delivered')).toBeInTheDocument();
    expect(within(panel).getByText('https://webhook.site/…1234')).toBeInTheDocument();
    expect(within(panel).getByText('Generic JSON')).toBeInTheDocument();
    expect(within(panel).getByText('HTTP 200')).toBeInTheDocument();
    expect(within(panel).getByText(DELIVERY_ID)).toBeInTheDocument();
    expect(within(panel).queryByRole('button', { name: 'Retry delivery' })).not.toBeInTheDocument();
  });

  it('lists every attempt with its status, trigger, error and timestamp', async () => {
    setupDelivery(deliveries('FAILED', [
      attempt(3, { trigger: 'MANUAL', status_code: null, error_code: 'TIMEOUT', error_message: 'no response', response_excerpt: null }),
      attempt(2, { status_code: 404, error_code: 'HTTP_404', error_message: 'HTTP 404 from destination' }),
      attempt(1, { status_code: 500, error_code: 'HTTP_500', error_message: 'HTTP 500 from destination' }),
    ]));
    const panel = await deliveryPanel();
    const items = within(await within(panel).findByRole('list', { name: 'Delivery attempts' })).getAllByRole('listitem');
    expect(items.map((li) => li.querySelector('.attempt-no').textContent)).toEqual(['#3', '#2', '#1']);
    expect(items[0]).toHaveTextContent('TIMEOUT');
    expect(items[0]).toHaveTextContent('manual retry');
    expect(items[0]).toHaveTextContent('No response within 10 s');
    expect(items[1]).toHaveTextContent('HTTP 404');
    expect(items[2]).toHaveTextContent('HTTP 500');
    expect(items[2]).toHaveTextContent('automatic');
    expect(within(panel).getByText(/Failed after 3 attempts/)).toBeInTheDocument();
  });

  it('retries a failed delivery and shows the new state', async () => {
    let state = deliveries('FAILED', [attempt(1, { status_code: 404, error_code: 'HTTP_404', error_message: 'HTTP 404 from destination' })]);
    const api = setupDelivery(state, {
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: () => json(state),
      [`POST /api/leads/${LEAD_ID}/webhook/retry`]: () => {
        state = deliveries('DELIVERED', [attempt(2, { trigger: 'MANUAL' }), state.deliveries[0].attempts[0]]);
        return json({ delivery_id: DELIVERY_ID, job_id: 'j1', webhook_status: 'PENDING' }, 202);
      },
    });
    const panel = await deliveryPanel();
    fireEvent.click(await within(panel).findByRole('button', { name: 'Retry delivery' }));
    expect(await within(panel).findByRole('status')).toHaveTextContent('Retry queued');
    expect(await within(panel).findByText('Delivered')).toBeInTheDocument();
    expect(api.calls.some((c) => c.init.method === 'POST' && c.url.pathname.endsWith('/webhook/retry'))).toBe(true);
    expect(within(panel).queryByRole('button', { name: 'Retry delivery' })).not.toBeInTheDocument();
  });

  it('explains a refused retry', async () => {
    setupDelivery(deliveries('FAILED', [attempt(1, { status_code: 400, error_code: 'HTTP_400' })]), {
      [`POST /api/leads/${LEAD_ID}/webhook/retry`]: () => json({ error: { code: 'WEBHOOK_RETRY_NOT_ALLOWED', message: 'The latest delivery is PENDING; only FAILED deliveries can be retried.', request_id: 'r' } }, 409),
    });
    const panel = await deliveryPanel();
    fireEvent.click(await within(panel).findByRole('button', { name: 'Retry delivery' }));
    expect(await within(panel).findByRole('alert')).toHaveTextContent('only FAILED deliveries can be retried');
  });

  it('says when no webhook is required for the lead', async () => {
    setupDelivery(deliveries('NOT_REQUIRED', null));
    const panel = await deliveryPanel();
    expect(await within(panel).findByText(/Not required: only auto-qualified and approved leads/)).toBeInTheDocument();
  });
});
