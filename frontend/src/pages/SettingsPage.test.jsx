import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import SettingsPage from './SettingsPage.jsx';
import { ME, TEST_USER, TEST_WORKSPACE, renderWithAuth } from '../test/fakeAuth.jsx';
import { json, mockApi } from '../test/mockApi.js';

function settings(overrides = {}) {
  return {
    configured: true, enabled: true, destination_redacted: 'https://webhook.site/…1234',
    adapter: 'generic', updated_at: '2026-12-03T09:00:00+00:00',
    recent_deliveries: { pending: 2, delivered: 7, failed: 1, total: 10, attempts: 14,
      last_attempt_at: '2026-12-03T09:30:00+00:00', last_delivered_at: '2026-12-03T09:29:00+00:00' },
    ...overrides,
  };
}

const READY = { status: 'ready', checks: { db: 'ok', migrations: 'ok', llm_configured: true, webhook_configured: true } };

const MEMBER_ME = { ...ME, workspaces: [{ ...TEST_WORKSPACE, role: 'member' }] };

function setup(routes = {}, { me = ME } = {}) {
  const api = mockApi({
    '/api/me': () => json(me),
    '/api/ready': () => json(READY),
    '/api/settings/webhook': () => json(settings()),
    '/api/workspace': () => json({ id: TEST_WORKSPACE.id, name: TEST_WORKSPACE.name, role: me.workspaces[0].role,
      members: [{ user_id: TEST_USER.id, email: TEST_USER.email, role: 'owner', joined_at: '2026-12-03T09:00:00+00:00' }] }),
    '/api/workspace/ingest-keys': () => json({ items: [] }),
    ...routes,
  });
  renderWithAuth(<SettingsPage />);
  return api;
}

const urlInput = () => screen.getByLabelText('Destination URL');
const saveButton = () => screen.getByRole('button', { name: 'Save configuration' });
const puts = (api) => api.calls.filter((c) => c.init.method === 'PUT');

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => vi.unstubAllGlobals());

describe('Settings: webhook', () => {
  it('shows the redacted destination, format, state and delivery statistics', async () => {
    setup();
    expect(await screen.findByText('https://webhook.site/…1234')).toBeInTheDocument();
    expect(screen.getByText(/Generic JSON/)).toBeInTheDocument();
    expect(screen.getByText('Active')).toBeInTheDocument();
    const stats = screen.getByLabelText('Delivery statistics');
    expect(within(stats).getByText('Delivered').nextElementSibling).toHaveTextContent('7');
    expect(within(stats).getByText('Pending').nextElementSibling).toHaveTextContent('2');
    expect(within(stats).getByText('Failed').nextElementSibling).toHaveTextContent('1');
    expect(within(stats).getByText('Attempts').nextElementSibling).toHaveTextContent('14');
  });

  it('shows a not-configured destination honestly', async () => {
    setup({ '/api/settings/webhook': () => json(settings({ configured: false, destination_redacted: null, adapter: null })) });
    expect(await screen.findByText('No destination saved')).toBeInTheDocument();
    expect(screen.getByText('Not configured')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Remove destination' })).not.toBeInTheDocument();
  });

  it('lets only the workspace owner change the destination', async () => {
    setup({}, { me: MEMBER_ME });
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: 'https://webhook.site/new-5678' } });
    expect(saveButton()).toBeDisabled();
    expect(screen.getByText('Only the workspace owner can change these settings.')).toBeInTheDocument();
  });

  it('saves a destination with the session token, never an operator secret', async () => {
    const api = setup({
      'PUT /api/settings/webhook': () => json(settings({ destination_redacted: 'https://webhook.site/…5678' })),
    });
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: ' https://webhook.site/new-5678 ' } });
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());

    expect(await screen.findByRole('status')).toHaveTextContent('Saved. New leads that qualify are sent to https://webhook.site/…5678');
    const [call] = puts(api);
    expect(JSON.parse(call.init.body)).toEqual({ url: 'https://webhook.site/new-5678', enabled: true });
    expect(call.init.headers.Authorization).toBe('Bearer test-access-token');
    expect(call.init.headers['X-Operator-Secret']).toBeUndefined();
    expect(urlInput()).toHaveValue('');
    // The access token never ends up in browser storage written by the app or in the URL.
    const stored = JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage });
    expect(stored).not.toContain('test-access-token');
    expect(String(call.url)).not.toContain('test-access-token');
  });

  it('toggles delivery without resending the destination URL', async () => {
    const api = setup({ 'PUT /api/settings/webhook': () => json(settings({ enabled: false })) });
    await screen.findByText('https://webhook.site/…1234');
    const toggle = screen.getByRole('switch');
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    expect(await screen.findByRole('status')).toHaveTextContent('Delivery is disabled');
    expect(JSON.parse(puts(api)[0].init.body)).toEqual({ enabled: false });
  });

  it.each([
    [403, 'WORKSPACE_OWNER_REQUIRED', 'Only the workspace owner can do this.', 'Only the workspace owner can change the webhook destination.'],
    [429, 'RATE_LIMITED', 'Too many failed attempts.', 'Too many attempts.'],
    [400, 'WEBHOOK_URL_UNSAFE', 'The destination address is private, local or reserved.', 'Destination refused: The destination address is private'],
    [400, 'WEBHOOK_URL_INVALID', 'The destination host could not be resolved.', 'Invalid destination: The destination host could not be resolved.'],
  ])('shows a clear error for %s %s', async (status, code, message, shown) => {
    setup({
      'PUT /api/settings/webhook': () => json({ error: { code, message, details: null, request_id: 'req_x' } }, status),
    });
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: 'https://internal.example/hook' } });
    await waitFor(() => expect(saveButton()).toBeEnabled());
    fireEvent.click(saveButton());
    expect(await screen.findByRole('alert')).toHaveTextContent(shown);
    expect(urlInput()).toHaveValue('https://internal.example/hook'); // kept so it can be fixed
  });

  it('rejects non-https URLs before sending anything', async () => {
    const api = setup();
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: 'http://webhook.site/x' } });
    expect(screen.getByRole('alert')).toHaveTextContent('must start with https://');
    expect(saveButton()).toBeDisabled();
    expect(puts(api)).toHaveLength(0);
  });

  it('removes the destination with url null', async () => {
    const api = setup({
      'PUT /api/settings/webhook': () => json(settings({ configured: false, destination_redacted: null, adapter: null })),
    });
    await screen.findByText('https://webhook.site/…1234');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Remove destination' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Remove destination' }));
    await waitFor(() => expect(puts(api)).toHaveLength(1));
    expect(JSON.parse(puts(api)[0].init.body)).toEqual({ url: null, enabled: true });
    expect(await screen.findByRole('status')).toHaveTextContent('Destination removed');
  });
});

describe('Settings: workspace', () => {
  it('lists members and shows a new ingest key exactly once', async () => {
    const created = { id: 'k1', label: 'Website', key: 'lt_ingest_SYNTHETICKEYVALUE',
      note: 'Shown once.' };
    const api = setup({ 'POST /api/workspace/ingest-keys': () => json(created, 201) });
    expect(await screen.findByLabelText('Members')).toHaveTextContent(TEST_USER.email);
    fireEvent.click(await screen.findByRole('button', { name: 'Create key' }));
    expect(await screen.findByText(created.key)).toBeInTheDocument();
    const post = api.calls.find((c) => c.init.method === 'POST');
    expect(JSON.parse(post.init.body)).toEqual({ label: 'Website' });
    const stored = JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage });
    expect(stored).not.toContain(created.key);
  });

  it('hides owner-only workspace actions from members', async () => {
    setup({}, { me: MEMBER_ME });
    await screen.findByLabelText('Members');
    expect(screen.queryByRole('button', { name: 'Create key' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Create invite code' })).not.toBeInTheDocument();
  });
});
