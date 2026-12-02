import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import App, { NAV_ITEMS } from './App.jsx';
import { json, mockApi } from './test/mockApi.js';

const EMPTY = {
  counts: { total: 0, auto_qualified: 0, needs_review: 0, approved: 0, rejected: 0,
    processing: 0, processing_failed: 0, duplicate_submissions: 0 },
  by_source: { email: 0, form: 0, dm: 0, transcript: 0 },
  webhook: { pending: 0, delivered: 0, failed: 0 },
  recent_leads: [], recent_batches: [], recent_failures: [],
};

function renderAt(path) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App />
    </MemoryRouter>,
  );
}

describe('App shell', () => {
  beforeEach(() => mockApi({ '/api/overview': () => json(EMPTY) }));
  afterEach(() => vi.unstubAllGlobals());

  it('renders the four PD-01 navigation areas', () => {
    renderAt('/');
    for (const item of NAV_ITEMS) {
      expect(screen.getByRole('link', { name: item.label })).toBeInTheDocument();
    }
  });

  it('lands directly on the dashboard overview without a login screen', async () => {
    renderAt('/');
    expect(screen.getByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
    expect(await screen.findByText('No leads yet')).toBeInTheDocument();
    expect(screen.queryByText(/log ?in|sign ?in|sign ?up|password/i)).not.toBeInTheDocument();
  });

  it('shows the real API health check in the sidebar status card', async () => {
    renderAt('/');
    const card = await screen.findByText('API online');
    expect(card).toHaveAttribute('data-state', 'online');
  });

  it('redirects unknown routes to the overview', () => {
    renderAt('/does-not-exist');
    expect(screen.getByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
  });
});
