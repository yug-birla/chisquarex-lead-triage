import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import LeadDetailPage from './LeadDetailPage.jsx';
import LeadManagementPage, { missingInfo } from './LeadManagementPage.jsx';
import { diffEdits, validateEdits } from '../components/ReviewEditor.jsx';
import { LEAD_ID, json, leadSummary, mockApi } from '../test/mockApi.js';

const AI = {
  contact_name: 'Asha Menon', email: 'asha.menon@gmail.com', company_name: null, company_domain: null,
  intent: 'SALES', urgency: 'LOW', budget: null, summary: 'Dental clinic wants reminders.',
  confidence_score: 0.7, missing_fields: ['company_name', 'company_domain', 'budget'],
};

const detail = (overrides = {}) => ({
  ...leadSummary({ status: 'NEEDS_REVIEW', webhook_status: 'NOT_REQUIRED', ...AI }),
  raw_text: 'Hello, this is Dr. Asha Menon (asha.menon@gmail.com).',
  channel: 'API', submission_count: 1, extracted: AI, original_extraction: AI, reviewed: false,
  reviewable: true, latest_review: null, latest_delivery: null,
  enrichment: {}, enrichment_checks: [
    { check_type: 'EMAIL_DOMAIN', status: 'OK', target: 'gmail.com', domain_valid: true, is_free_email: true, mx_hosts: ['mx.gmail.com'], errors: [], duration_ms: 20 },
  ],
  routing_reason: 'NEEDS_REVIEW: free email domain (gmail.com); no live company website.',
  routing_rules: [{ rule: 'T3_BUSINESS_EMAIL', passed: false, detail: 'free email domain (gmail.com)' }],
  processing: { pipeline_run_id: 'r1', trigger: 'INGEST', run_status: 'COMPLETED', stage: 'DONE', extraction_outcome: 'VALID', provider: 'gemini', model: 'm', normalizations: [], validation_errors: [] },
  ...overrides,
});

const noDeliveries = () => json({ lead_id: LEAD_ID, webhook_status: 'NOT_REQUIRED', deliveries: [] });
const noHistory = () => json({ lead_id: LEAD_ID, review_versions: [] });

function renderDetail() {
  return render(
    <MemoryRouter initialEntries={[`/leads/${LEAD_ID}`]}>
      <Routes><Route path="/leads/:leadId" element={<LeadDetailPage />} /></Routes>
    </MemoryRouter>,
  );
}

function renderQueue() {
  return render(
    <MemoryRouter initialEntries={['/leads?status=NEEDS_REVIEW']}>
      <Routes><Route path="/leads" element={<LeadManagementPage />} /></Routes>
    </MemoryRouter>,
  );
}

afterEach(() => vi.unstubAllGlobals());

describe('Review queue', () => {
  it('lists leads awaiting review with confidence, missing info and a review action', async () => {
    const { calls } = mockApi({
      '/api/leads': () => json({ items: [leadSummary({ status: 'NEEDS_REVIEW', ...AI })], page: 1, page_size: 25, total: 1, total_pages: 1 }),
    });
    renderQueue();
    const table = within(await screen.findByRole('table', { name: 'Review queue' }));
    expect(table.getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Lead', 'Contact', 'Company', 'Intent', 'Source', 'Confidence', 'Missing information', 'Submitted', 'Review',
    ]);
    expect(table.getByText('Asha Menon')).toBeInTheDocument();
    expect(table.getByText('0.70')).toBeInTheDocument();
    expect(table.getAllByText('Company')).toHaveLength(2); // column header + missing chip
    expect(table.getByText('Budget')).toBeInTheDocument();
    expect(table.getByRole('link', { name: /Review lead/ })).toHaveAttribute('href', `/leads/${LEAD_ID}`);
    expect(calls[0].url.searchParams.get('status')).toBe('NEEDS_REVIEW');
  });

  it('shows a loading state, then an explicit empty queue', async () => {
    let release;
    mockApi({ '/api/leads': () => new Promise((r) => { release = () => r(json({ items: [], page: 1, page_size: 25, total: 0, total_pages: 0 })); }) });
    renderQueue();
    expect(await screen.findByText('Loading leads')).toBeInTheDocument();
    release();
    expect(await screen.findByText('Review queue is empty')).toBeInTheDocument();
  });

  it('computes missing information like the backend', () => {
    expect(missingInfo({ contact_name: 'A', email: null, company_name: '', company_domain: 'x.io', budget: undefined }))
      .toEqual(['email', 'company_name', 'budget']);
  });
});

describe('Review detail', () => {
  it('shows raw message, immutable AI extraction, evidence, routing reason and the editor', async () => {
    mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(detail()),
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: noDeliveries,
    });
    renderDetail();
    expect(await screen.findByRole('heading', { name: 'Human review' })).toBeInTheDocument();
    expect(screen.getByText(/Hello, this is Dr. Asha Menon/)).toBeInTheDocument();
    const ai = screen.getByRole('region', { name: 'Original AI extraction' });
    expect(within(ai).getByText('Immutable · AI output')).toBeInTheDocument();
    expect(within(ai).queryByRole('textbox')).toBeNull(); // read-only
    expect(screen.getByText('mx.gmail.com')).toBeInTheDocument();
    expect(screen.getByText(/free email domain \(gmail.com\); no live/)).toBeInTheDocument();
    expect(screen.getByLabelText(/^Email/)).toHaveValue('asha.menon@gmail.com');
    expect(screen.getByText(/No changes\. The lead will be reviewed/)).toBeInTheDocument();
  });

  it('validates edits before sending and previews the change', async () => {
    const { calls } = mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(detail()),
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: noDeliveries,
    });
    renderDetail();
    const email = await screen.findByLabelText(/^Email/);
    fireEvent.change(email, { target: { value: 'not-an-email' } });
    expect(screen.getByText('Enter a valid email address or leave it empty.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Approve/ }));
    expect(screen.getByRole('alert')).toHaveTextContent('Fix the highlighted fields');
    expect(calls.some((c) => c.init.method === 'POST')).toBe(false);

    fireEvent.change(email, { target: { value: 'asha@smiledental.in' } });
    const preview = within(screen.getByRole('region', { name: 'Change preview' }));
    expect(preview.getByText('asha.menon@gmail.com').tagName).toBe('DEL');
    expect(preview.getByText('asha@smiledental.in').tagName).toBe('INS');
    expect(preview.getByRole('note')).toHaveTextContent('not verified');
    expect(screen.getByText('Edited by reviewer')).toBeInTheDocument();
  });

  it('approves with only the changed fields and shows the outcome and delivery status', async () => {
    let reviewed = false;
    const { calls } = mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(reviewed
        ? detail({ status: 'APPROVED', webhook_status: 'DELIVERED', reviewable: false, reviewed: true,
          extracted: { ...AI, budget: '$5k', missing_fields: ['company_name', 'company_domain'] },
          latest_review: { version: 1, reviewer_label: 'Ops', action: 'APPROVE' }, updated_at: 'later' })
        : detail()),
      [`POST /api/leads/${LEAD_ID}/review`]: () => {
        reviewed = true;
        return json({ lead_id: LEAD_ID, status: 'APPROVED', review_version: 1, review_version_id: 'v1', changes: [{ field: 'budget', before: null, after: '$5k' }], unverified_fields: [], webhook_status: 'PENDING', delivery_id: 'd1' });
      },
      [`/api/leads/${LEAD_ID}/review-history`]: () => json({ lead_id: LEAD_ID, review_versions: reviewed ? [
        { id: 'v1', version: 1, action: 'APPROVE', reviewer_label: 'Ops', changes: [{ field: 'budget', before: null, after: '$5k' }], previous_lead_status: 'NEEDS_REVIEW', created_at: '2026-12-03T10:00:00+00:00', delivery_id: 'd1', delivery_status: 'DELIVERED' },
      ] : [] }),
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: () => json(reviewed ? {
        lead_id: LEAD_ID, webhook_status: 'DELIVERED', deliveries: [{
          delivery: { id: 'd1', event_type: 'lead.approved', status: 'DELIVERED', attempt_count: 1, retry_allowed: false, attempt_in_progress: false, created_at: '2026-12-03T10:00:00+00:00', delivered_at: '2026-12-03T10:00:01+00:00' },
          attempts: [{ attempt_no: 1, trigger: 'AUTO', status_code: 200, adapter: 'generic', destination_redacted: 'https://hook/…abcd', started_at: '2026-12-03T10:00:01+00:00', duration_ms: 50 }],
        }],
      } : { lead_id: LEAD_ID, webhook_status: 'NOT_REQUIRED', deliveries: [] }),
    });
    renderDetail();
    fireEvent.change(await screen.findByLabelText(/^Budget/), { target: { value: ' $5k ' } });
    fireEvent.change(screen.getByLabelText('Reviewer label'), { target: { value: 'Ops' } });
    fireEvent.click(screen.getByRole('button', { name: 'Approve with edits' }));

    expect(await screen.findByRole('status')).toHaveTextContent('Approved as review version 1');
    const post = calls.find((c) => c.init.method === 'POST');
    expect(JSON.parse(post.init.body)).toEqual({ action: 'APPROVE', reviewer_label: 'Ops', edited_fields: { budget: '$5k' } });
    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Human review' })).toBeNull());
    expect(await screen.findByRole('heading', { name: 'Review history' })).toBeInTheDocument();
    expect(screen.getByText('v1')).toBeInTheDocument();
    expect(await screen.findByText('HTTP 200')).toBeInTheDocument();
    expect(screen.getAllByText('Reviewer').length).toBeGreaterThan(0); // edited field marker
  });

  it('rejects without creating a delivery', async () => {
    let reviewed = false;
    mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(reviewed ? detail({ status: 'REJECTED', reviewable: false, reviewed: true, latest_review: { version: 1, reviewer_label: 'Evaluator' }, updated_at: 'later' }) : detail()),
      [`POST /api/leads/${LEAD_ID}/review`]: () => {
        reviewed = true;
        return json({ lead_id: LEAD_ID, status: 'REJECTED', review_version: 1, review_version_id: 'v1', changes: [], unverified_fields: [], webhook_status: 'NOT_REQUIRED', delivery_id: null });
      },
      [`/api/leads/${LEAD_ID}/review-history`]: noHistory,
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: noDeliveries,
    });
    renderDetail();
    fireEvent.click(await screen.findByRole('button', { name: 'Reject' }));
    expect(await screen.findByRole('status')).toHaveTextContent('No webhook delivery was created');
    expect(await screen.findByText('No webhook delivery was created for this lead.')).toBeInTheDocument();
  });

  it('explains a review conflict', async () => {
    mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(detail()),
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: noDeliveries,
      [`POST /api/leads/${LEAD_ID}/review`]: () => json({ error: { code: 'REVIEW_CONFLICT', message: 'This lead was reviewed by another request; reload it.' } }, 409),
    });
    renderDetail();
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('reviewed by another request');
    expect(screen.getByRole('button', { name: 'Approve' })).toBeEnabled();
  });

  it('shows server field errors next to the field', async () => {
    mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(detail()),
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: noDeliveries,
      [`POST /api/leads/${LEAD_ID}/review`]: () => json({ error: { code: 'INVALID_REVIEW_FIELDS', message: 'One or more edited fields are invalid.', details: { fields: { company_domain: 'is a free email provider, not a company domain' } } } }, 400),
    });
    renderDetail();
    fireEvent.change(await screen.findByLabelText(/^Company domain/), { target: { value: 'gmail.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Approve with edits' }));
    expect(await screen.findByText('is a free email provider, not a company domain')).toBeInTheDocument();
  });

  it('marks reviewer-corrected evidence as unverified on a reviewed lead', async () => {
    mockApi({
      [`/api/leads/${LEAD_ID}`]: () => json(detail({ status: 'APPROVED', reviewable: false, reviewed: true,
        extracted: { ...AI, email: 'asha@smiledental.in' }, latest_review: { version: 1, reviewer_label: 'Ops' } })),
      [`/api/leads/${LEAD_ID}/review-history`]: () => json({ lead_id: LEAD_ID, review_versions: [
        { id: 'v1', version: 1, action: 'APPROVE', reviewer_label: 'Ops', changes: [{ field: 'email', before: 'asha.menon@gmail.com', after: 'asha@smiledental.in' }], previous_lead_status: 'NEEDS_REVIEW', created_at: '2026-12-03T10:00:00+00:00', delivery_id: 'd1', delivery_status: 'FAILED' },
      ] }),
      [`/api/leads/${LEAD_ID}/webhook/attempts`]: noDeliveries,
    });
    renderDetail();
    expect(await screen.findByText(/corrected value has not been verified/)).toBeInTheDocument();
    expect(await screen.findByText('Not verified')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Human review' })).toBeNull();
  });
});

describe('review helpers', () => {
  it('validates and diffs', () => {
    expect(validateEdits({ email: 'x', company_domain: 'nope', summary: ' ' })).toEqual({
      email: expect.any(String), company_domain: expect.any(String), summary: expect.any(String),
    });
    expect(diffEdits(AI, { ...AI, budget: '  $1 ', contact_name: '' })).toEqual([
      { field: 'contact_name', before: 'Asha Menon', after: null },
      { field: 'budget', before: null, after: '$1' },
    ]);
  });
});
