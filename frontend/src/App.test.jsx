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
    renderAt('/app');
    expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
    for (const item of NAV_ITEMS) {
      expect(screen.getByRole('link', { name: item.label })).toBeInTheDocument();
    }
  });

  it('sends a signed-out visitor of the customer app to the login screen and shows no data', async () => {
    renderAt('/app', { client: fakeAuthClient({ signedIn: false }) });
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Pipeline overview' })).not.toBeInTheDocument();
    expect(api.calls.some((c) => c.url.pathname === '/api/overview')).toBe(false);
  });

  it('restores the session, loads the workspace and authenticates every API call', async () => {
    renderAt('/app');
    expect(await screen.findByText('No leads yet')).toBeInTheDocument();
    const overview = api.calls.find((c) => c.url.pathname === '/api/overview');
    expect(overview.init.headers.Authorization).toBe('Bearer test-access-token');
    expect(overview.init.headers['X-Workspace-Id']).toBe(TEST_WORKSPACE.id);
    expect(screen.getByText(TEST_USER.email)).toBeInTheDocument();
  });

  it('signs out back to the login screen', async () => {
    const { client } = renderAt('/app');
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

  it('redirects unknown customer routes to the customer overview', async () => {
    renderAt('/app/does-not-exist');
    expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
  });
});

describe('post-login redirect', () => {
  it('only returns to same-origin app paths', async () => {
    const { safeRedirect } = await import('./pages/AuthPage.jsx');
    expect(safeRedirect('/app/leads?status=APPROVED')).toBe('/app/leads?status=APPROVED');
    expect(safeRedirect('/app')).toBe('/app');
    // Public evaluation pages are never a post-login destination: users land in /app.
    for (const publicPath of ['/', '/leads', '/overview', '/application']) {
      expect(safeRedirect(publicPath)).toBe('/app');
    }
    for (const bad of ['//evil.example', '/\\evil.example', 'https://evil.example', '', null, '/x\u0000y']) {
      expect(safeRedirect(bad)).toBe('/app');
    }
  });
});

describe('public evaluation mode (M15.1)', () => {
  let api;
  beforeEach(() => {
    api = mockApi({
      '/api/overview': () => json(EMPTY),
      '/api/me': () => json(ME),
      '/api/ready': () => json({ status: 'ready', checks: { db: 'ok', migrations: 'ok', llm_configured: true, webhook_configured: false } }),
      '/api/settings/webhook': () => json({ configured: false, enabled: false, destination_redacted: null, adapter: null,
        updated_at: null, recent_deliveries: { pending: 0, delivered: 0, failed: 0, total: 0, attempts: 0 } }),
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it('opens the dashboard at / without any sign-in', async () => {
    renderAt('/', { client: fakeAuthClient({ signedIn: false }) });
    expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Sign in' })).not.toBeInTheDocument();
    for (const item of NAV_ITEMS) {
      expect(screen.getByRole('link', { name: item.label })).toBeInTheDocument();
    }
  });

  it('warns that the workspace is a shared demo and offers sign-in', async () => {
    renderAt('/', { client: fakeAuthClient({ signedIn: false }) });
    const note = await screen.findByRole('note', { name: 'Public evaluation workspace' });
    expect(note).toHaveTextContent(/do not enter real customer or other sensitive information/i);
    expect(screen.getAllByRole('link', { name: 'Sign in' })[0]).toHaveAttribute('href', '/login');
  });

  it('sends public data calls without credentials or a workspace, even when signed in', async () => {
    renderAt('/', { client: fakeAuthClient({ signedIn: true }) });
    await screen.findByText('No leads yet');
    const overview = api.calls.find((c) => c.url.pathname === '/api/overview');
    expect(overview.init.headers.Authorization).toBeUndefined();
    expect(overview.init.headers['X-Workspace-Id']).toBeUndefined();
  });

  it('keeps public links inside the public routes and customer links inside /app', async () => {
    const first = renderAt('/', { client: fakeAuthClient({ signedIn: false }) });
    await screen.findByText('No leads yet');
    expect(screen.getByRole('link', { name: 'Lead Management' })).toHaveAttribute('href', '/leads');
    first.unmount();
    renderAt('/app');
    await screen.findByText('No leads yet');
    expect(screen.getByRole('link', { name: 'Lead Management' })).toHaveAttribute('href', '/app/leads');
    expect(screen.getByRole('link', { name: 'Overview' })).toHaveAttribute('href', '/app');
  });

  it('hides workspace administration on the public settings page', async () => {
    renderAt('/settings', { client: fakeAuthClient({ signedIn: false }) });
    expect(await screen.findByRole('heading', { name: 'Settings' })).toBeInTheDocument();
    await screen.findByText('Connected');
    expect(api.calls.some((c) => c.url.pathname.startsWith('/api/workspace'))).toBe(false);
    const webhook = api.calls.find((c) => c.url.pathname === '/api/settings/webhook');
    expect(webhook.init.headers.Authorization).toBeUndefined();
  });

  it('redirects unknown public routes to the public overview', async () => {
    renderAt('/does-not-exist', { client: fakeAuthClient({ signedIn: false }) });
    expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
  });
});

describe('evaluation build (VITE_APP_MODE=evaluation, M15.2)', () => {
  let api;
  beforeEach(() => {
    api = mockApi({
      '/api/overview': () => json(EMPTY),
      '/api/me': () => json(ME),
      '/api/ready': () => json({ status: 'ready', checks: { db: 'ok', migrations: 'ok', llm_configured: true, webhook_configured: false } }),
      '/api/settings/webhook': () => json({ configured: false, enabled: false, destination_redacted: null, adapter: null,
        updated_at: null, recent_deliveries: { pending: 0, delivered: 0, failed: 0, total: 0, attempts: 0 } }),
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  const renderEval = (path, client = fakeAuthClient({ signedIn: false })) =>
    renderWithAuth(<App appMode="evaluation" />, { path, client });

  it('opens the dashboard at / with the shared-workspace banner', async () => {
    renderEval('/');
    expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
    expect(screen.getByRole('note', { name: 'Public evaluation workspace' }))
      .toHaveTextContent(/do not enter real customer or other sensitive information/i);
  });

  it('renders no sign-in or sign-up link anywhere', async () => {
    renderEval('/');
    await screen.findByText('No leads yet');
    expect(screen.queryByRole('link', { name: /sign in|sign up|create an account/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/sign in/i)).not.toBeInTheDocument();
  });

  it.each(['/login', '/signup', '/forgot-password', '/reset-password', '/app', '/app/leads'])(
    'never shows an authentication screen at %s (falls back to the dashboard)',
    async (path) => {
      renderEval(path);
      expect(await screen.findByRole('heading', { name: 'Pipeline overview' })).toBeInTheDocument();
      for (const name of ['Sign in', 'Create your account', 'Reset your password', 'Set a new password']) {
        expect(screen.queryByRole('heading', { name })).not.toBeInTheDocument();
      }
      expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument();
    },
  );

  it('sends no session or workspace header with data requests, even if a session exists', async () => {
    renderEval('/', fakeAuthClient({ signedIn: true }));
    await screen.findByText('No leads yet');
    const data = api.calls.filter((c) => c.url.pathname.startsWith('/api/') && c.url.pathname !== '/api/health');
    expect(data.length).toBeGreaterThan(0);
    for (const call of data) {
      expect(call.init.headers.Authorization).toBeUndefined();
      expect(call.init.headers['X-Workspace-Id']).toBeUndefined();
    }
  });

  it('has no auth client in the built configuration, so no account lookup happens', async () => {
    renderEval('/', null);
    await screen.findByText('No leads yet');
    expect(api.calls.some((c) => c.url.pathname === '/api/me')).toBe(false);
  });

  it('keeps the public settings page free of workspace administration', async () => {
    renderEval('/settings');
    await screen.findByText('Connected');
    expect(api.calls.some((c) => c.url.pathname.startsWith('/api/workspace'))).toBe(false);
  });
});

describe('SaaS build keeps authentication (M15.2)', () => {
  beforeEach(() => mockApi({ '/api/overview': () => json(EMPTY), '/api/me': () => json(ME) }));
  afterEach(() => vi.unstubAllGlobals());

  it.each([['/login', 'Sign in'], ['/signup', 'Create your account'], ['/forgot-password', 'Reset your password']])(
    'renders %s', async (path, heading) => {
      renderWithAuth(<App appMode="saas" />, { path, client: fakeAuthClient({ signedIn: false }) });
      expect(await screen.findByRole('heading', { name: heading })).toBeInTheDocument();
    },
  );

  it('keeps /app private and offers sign-in from the public pages', async () => {
    renderWithAuth(<App appMode="saas" />, { path: '/app', client: fakeAuthClient({ signedIn: false }) });
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
  });
});
