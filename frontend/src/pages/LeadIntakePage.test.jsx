import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import LeadIntakePage, { PRESETS, curlExample } from './LeadIntakePage.jsx';
import { API_BASE_URL } from '../lib/config.js';
import { LEAD_ID, json, mockApi } from '../test/mockApi.js';

const RESULT = {
  lead_id: LEAD_ID,
  status: 'NEEDS_REVIEW',
  extracted: { contact_name: null, email: 'doc.rahul99@gmail.com', company_name: null, company_domain: null, intent: 'SALES', urgency: 'MEDIUM', budget: null, summary: 'Clinic asks about AI agents.', confidence_score: 0.9, missing_fields: ['contact_name', 'company_name', 'company_domain', 'budget'] },
  enrichment: { domain_valid: true, is_free_email: true, website_live: null, website_status_code: null, website_title: null, enrichment_errors: [] },
  routing_reason: 'NEEDS_REVIEW: sender not verified: email uses a free provider (gmail.com).',
  submission_id: 's1', pipeline_run_id: 'r1', processing_status: 'COMPLETED', webhook_status: 'NOT_REQUIRED',
  duplicate: false, duplicate_match_reason: null, extraction_outcome: 'VALID', request_id: 'req_1',
};

const renderPage = (path = '/intake') => render(<MemoryRouter initialEntries={[path]}><LeadIntakePage /></MemoryRouter>);

afterEach(() => vi.unstubAllGlobals());

describe('LeadIntakePage', () => {
  it('fills the form from each sample preset', () => {
    mockApi({});
    renderPage();
    for (const preset of PRESETS) {
      fireEvent.click(screen.getByRole('button', { name: new RegExp(preset.title) }));
      expect(screen.getByLabelText('Message')).toHaveValue(preset.text);
      expect(screen.getByLabelText('Source')).toHaveValue(preset.source);
    }
    expect(PRESETS.map((p) => p.id)).toEqual(['freightpulse', 'clinic', 'spam']);
    expect(PRESETS[0].text).toContain('FreightPulse');
    expect(PRESETS[1].text).toContain('doc.rahul99@gmail.com');
  });

  it('shows the character count', () => {
    mockApi({});
    renderPage();
    fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'hello' } });
    expect(screen.getByText('5 / 10,000')).toBeInTheDocument();
  });

  it('blocks an empty submission without calling the API', () => {
    const { calls } = mockApi({});
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: 'Process lead' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Paste the message you want to process.');
    expect(calls.filter((c) => c.url.pathname === '/api/ingest')).toHaveLength(0);
  });

  it('submits to POST /api/ingest, shows progress, then the routed result', async () => {
    let release;
    const { calls } = mockApi({ 'POST /api/ingest': () => new Promise((r) => { release = () => r(json(RESULT, 201)); }) });
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: /Clinic inquiry/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Process lead' }));
    expect(await screen.findByRole('button', { name: 'Processing…' })).toBeDisabled();
    expect(screen.getByText(/live DNS and website checks/)).toBeInTheDocument();
    release();
    expect(await screen.findByText(RESULT.routing_reason)).toBeInTheDocument();
    const ingest = calls.find((c) => c.url.pathname === '/api/ingest');
    expect(JSON.parse(ingest.init.body)).toEqual({ source: 'email', raw_text: PRESETS[1].text });
    expect(ingest.init.headers['X-Intake-Channel']).toBe('form');
    expect(screen.getByText('Needs review')).toBeInTheDocument();
    expect(screen.getByText('0.90')).toBeInTheDocument();
    expect(screen.getAllByText('Not checked').length).toBeGreaterThan(0); // website never checked
    expect(screen.getByRole('link', { name: 'Open lead LD-7C1F2A' })).toHaveAttribute('href', `/leads/${LEAD_ID}`);
  });

  it('acknowledges an anonymous duplicate without lead contents (M15.1)', async () => {
    mockApi({ 'POST /api/ingest': () => json({ accepted: true, duplicate: true, duplicate_match_reason: 'fingerprint',
      lead_id: LEAD_ID, submission_id: 's2', request_id: 'req_2' }, 200) });
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: /Clinic inquiry/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Process lead' }));
    expect(await screen.findByText(/already submitted/)).toBeInTheDocument();
    expect(screen.getByText('Duplicate of an existing lead')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open lead LD-7C1F2A' })).toHaveAttribute('href', `/leads/${LEAD_ID}`);
  });

  it('shows server validation errors next to the message field', async () => {
    mockApi({ 'POST /api/ingest': () => json({ error: { code: 'INVALID_RAW_TEXT', message: 'raw_text must be a non-empty string.', request_id: 'r' } }, 400) });
    renderPage();
    fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'x' } });
    fireEvent.click(screen.getByRole('button', { name: 'Process lead' }));
    expect(await screen.findByText('raw_text must be a non-empty string.')).toBeInTheDocument();
  });

  it('shows other API failures with the request ID', async () => {
    mockApi({ 'POST /api/ingest': () => json({ error: { code: 'RATE_LIMITED', message: 'Rate limit exceeded for lead ingestion.', request_id: 'req_429' } }, 429) });
    renderPage();
    fireEvent.change(screen.getByLabelText('Message'), { target: { value: 'hello there' } });
    fireEvent.click(screen.getByRole('button', { name: 'Process lead' }));
    await waitFor(() => expect(screen.getByText('The lead was not processed')).toBeInTheDocument());
    expect(screen.getByText(/req_429/)).toBeInTheDocument();
  });

  it('documents the public API with the configured base URL', () => {
    mockApi({});
    renderPage('/intake?tab=api');
    expect(screen.getAllByText(`${API_BASE_URL}/api/ingest`).length).toBeGreaterThan(0);
    expect(curlExample('https://api.example.test')).toContain('curl -X POST "https://api.example.test/api/ingest"');
    expect(screen.getByText('INVALID_RAW_TEXT')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /OpenAPI documentation/ })).toHaveAttribute('href', `${API_BASE_URL}/api/docs`);
  });
});
