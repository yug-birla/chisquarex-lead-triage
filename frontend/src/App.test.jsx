import { fireEvent, screen } from '@testing-library/react';
import App, { NAV_ITEMS } from './App.jsx';
import { json, mockApi } from './test/mockApi.js';
import { ME, TEST_USER, TEST_WORKSPACE, fakeAuthClient, renderWithAuth } from './test/fakeAuth.jsx';

const EMPTY = {
  counts: { total: 0, auto_qualified: 0, needs_review: 0, approved: 0, rejected: 0,
    processing: 0, processing_failed: 0, duplicate_submissions: 0 },
  by_source: { email: 0, form: 0, dm: 0, transcript: 0 },
  webhook: { pending: 0, delivered: 0, failed: 0 },
  recent_leads: [], recent_batches: [], recent_failures: [],
};

function renderAt(path, options) {
  return renderWithAuth(<App />, { path, ...options });
}

describe('App shell', () => {
  let api;
  beforeEach(() => {
    api = mockApi({ '/api/overview': () => json(EMPTY), '/api/me': () => json(ME) });
  });
  afterEach(() => vi.unstubAllGlobals());

  it('renders the four PD-01 navigation areas once signed in', async () => {
    renderAt('/');
    expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
    for (const item of NAV_ITEMS) {
      expect(screen.getByRole('link', { name: item.label })).toBeInTheDocument();
    }
  });

  it('sends a signed-out visitor to the login screen and shows no data', async () => {
    renderAt('/overview', { client: fakeAuthClient({ signedIn: false }) });
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Pipeline overview' })).not.toBeInTheDocument();
    expect(api.calls.some((c) => c.url.pathname === '/api/overview')).toBe(false);
  });

  it('restores the session, loads the workspace and authenticates every API call', async () => {
    renderAt('/overview');
    expect(await screen.findByText('No leads yet')).toBeInTheDocument();
    const overview = api.calls.find((c) => c.url.pathname === '/api/overview');
    expect(overview.init.headers.Authorization).toBe('Bearer test-access-token');
    expect(overview.init.headers['X-Workspace-Id']).toBe(TEST_WORKSPACE.id);
    expect(screen.getByText(TEST_USER.email)).toBeInTheDocument();
  });

  it('signs out back to the login screen', async () => {
    const { client } = renderAt('/overview');
    await screen.findByText('No leads yet');
    fireEvent.click(screen.getByRole('button', { name: 'Sign out' }));
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
    expect(client.auth.signOut).toHaveBeenCalled();
  });

  it('shows the real API health check in the sidebar status card', async () => {
    renderAt('/');
    const card = await screen.findByText('API online');
    expect(card).toHaveAttribute('data-state', 'online');
  });

  it('redirects unknown routes to the overview', async () => {
    renderAt('/does-not-exist');
    expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
  });
});

describe('post-login redirect', () => {
  it('only returns to same-origin app paths', async () => {
    const { safeRedirect } = await import('./pages/AuthPage.jsx');
    expect(safeRedirect('/leads?status=APPROVED')).toBe('/leads?status=APPROVED');
    for (const bad of ['//evil.example', '/\\evil.example', 'https://evil.example', '', null, '/x\u0000y']) {
      expect(safeRedirect(bad)).toBe('/overview');
    }
  });
});
