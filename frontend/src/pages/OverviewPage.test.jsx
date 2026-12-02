import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import OverviewPage from './OverviewPage.jsx';
import { json, leadSummary, mockApi } from '../test/mockApi.js';

const OVERVIEW = {
  counts: { total: 7, auto_qualified: 2, needs_review: 3, approved: 1, rejected: 1,
    processing: 0, processing_failed: 0, duplicate_submissions: 2 },
  by_source: { email: 4, form: 1, dm: 2, transcript: 0 },
  webhook: { pending: 1, delivered: 2, failed: 0 },
  recent_leads: [leadSummary()],
  recent_batches: [],
  recent_failures: [],
};

const renderPage = () => render(<MemoryRouter><OverviewPage /></MemoryRouter>);

afterEach(() => vi.unstubAllGlobals());

describe('OverviewPage', () => {
  it('shows KPI values exactly as returned by the API', async () => {
    mockApi({ '/api/overview': () => json(OVERVIEW) });
    renderPage();
    expect(await screen.findByTestId('total-leads')).toHaveTextContent('7');
    for (const [label, value] of [['Auto-qualified', '2'], ['Needs review', '3'],
      ['Approved', '1'], ['Rejected', '1'], ['In progress', '0'], ['Processing failed', '0']]) {
      const card = screen.getAllByText(label).find((el) => el.classList.contains('stat-label'));
      expect(within(card.parentElement).getByText(value)).toBeInTheDocument();
    }
    expect(screen.getByRole('link', { name: 'LD-7C1F2A' })).toHaveAttribute('href', `/leads/${OVERVIEW.recent_leads[0].lead_id}`);
    expect(screen.getByText(/2 duplicate submissions linked/)).toBeInTheDocument();
  });

  it('links stat cards to the matching filtered list', async () => {
    mockApi({ '/api/overview': () => json(OVERVIEW) });
    renderPage();
    await screen.findByTestId('total-leads');
    const link = screen.getAllByRole('link').find((a) => a.getAttribute('href') === '/leads?status=REJECTED');
    expect(link).toBeTruthy();
  });

  it('shows an empty state with a call to action when there are no leads', async () => {
    mockApi({ '/api/overview': () => json({ ...OVERVIEW, counts: { ...OVERVIEW.counts, total: 0 }, recent_leads: [] }) });
    renderPage();
    expect(await screen.findByText('No leads yet')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Submit the first lead' })).toHaveAttribute('href', '/intake');
  });

  it('shows an error with the request ID and a retry action', async () => {
    mockApi({ '/api/overview': () => json({ error: { code: 'SERVICE_UNAVAILABLE', message: 'Lead storage is not configured.', request_id: 'req_abc' } }, 503) });
    renderPage();
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Lead storage is not configured.');
    expect(alert).toHaveTextContent('req_abc');
    expect(within(alert).getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });
});
