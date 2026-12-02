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
