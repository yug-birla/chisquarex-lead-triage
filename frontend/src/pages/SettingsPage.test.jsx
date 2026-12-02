import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import SettingsPage from './SettingsPage.jsx';
import { json, mockApi } from '../test/mockApi.js';

const SECRET = 'synthetic-operator-secret-for-tests-0123456789';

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

function setup(routes = {}) {
  const api = mockApi({
    '/api/ready': () => json(READY),
    '/api/settings/webhook': () => json(settings()),
    ...routes,
  });
  render(<MemoryRouter><SettingsPage /></MemoryRouter>);
  return api;
}

const urlInput = () => screen.getByLabelText('Destination URL');
const secretInput = () => screen.getByLabelText('Operator secret');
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

  it('requires the operator secret before saving', async () => {
    setup();
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: 'https://webhook.site/new-5678' } });
    expect(saveButton()).toBeDisabled();
    fireEvent.change(secretInput(), { target: { value: SECRET } });
    expect(saveButton()).toBeEnabled();
    expect(secretInput()).toHaveAttribute('type', 'password');
  });

  it('saves a destination with the secret only in the request header, then clears it', async () => {
    const api = setup({
      'PUT /api/settings/webhook': () => json(settings({ destination_redacted: 'https://webhook.site/…5678' })),
    });
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: ' https://webhook.site/new-5678 ' } });
    fireEvent.change(secretInput(), { target: { value: SECRET } });
    fireEvent.click(saveButton());

    expect(await screen.findByRole('status')).toHaveTextContent('Saved. New leads that qualify are sent to https://webhook.site/…5678');
    const [call] = puts(api);
    expect(JSON.parse(call.init.body)).toEqual({ url: 'https://webhook.site/new-5678', enabled: true });
    expect(call.init.headers['X-Operator-Secret']).toBe(SECRET);
    expect(secretInput()).toHaveValue('');
    expect(urlInput()).toHaveValue('');
    // The secret is never persisted in browser storage or the URL.
    const stored = JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage });
    expect(stored).not.toContain(SECRET);
    expect(String(call.url)).not.toContain(SECRET);
  });

  it('toggles delivery without resending the destination URL', async () => {
    const api = setup({ 'PUT /api/settings/webhook': () => json(settings({ enabled: false })) });
    await screen.findByText('https://webhook.site/…1234');
    const toggle = screen.getByRole('switch');
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    fireEvent.change(secretInput(), { target: { value: SECRET } });
    fireEvent.click(saveButton());
    expect(await screen.findByRole('status')).toHaveTextContent('Delivery is disabled');
    expect(JSON.parse(puts(api)[0].init.body)).toEqual({ enabled: false });
  });

  it.each([
    [403, 'OPERATOR_SECRET_INVALID', 'The operator secret is not valid.', 'The operator secret is not valid. Nothing was changed.'],
    [429, 'RATE_LIMITED', 'Too many failed attempts.', 'Too many attempts.'],
    [400, 'WEBHOOK_URL_UNSAFE', 'The destination address is private, local or reserved.', 'Destination refused: The destination address is private'],
    [400, 'WEBHOOK_URL_INVALID', 'The destination host could not be resolved.', 'Invalid destination: The destination host could not be resolved.'],
  ])('shows a clear error for %s %s and clears the secret', async (status, code, message, shown) => {
    setup({
      'PUT /api/settings/webhook': () => json({ error: { code, message, details: null, request_id: 'req_x' } }, status),
    });
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: 'https://internal.example/hook' } });
    fireEvent.change(secretInput(), { target: { value: SECRET } });
    fireEvent.click(saveButton());
    expect(await screen.findByRole('alert')).toHaveTextContent(shown);
    expect(secretInput()).toHaveValue('');
    expect(urlInput()).toHaveValue('https://internal.example/hook'); // kept so it can be fixed
  });

  it('rejects non-https URLs before sending anything', async () => {
    const api = setup();
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(urlInput(), { target: { value: 'http://webhook.site/x' } });
    fireEvent.change(secretInput(), { target: { value: SECRET } });
    expect(screen.getByRole('alert')).toHaveTextContent('must start with https://');
    expect(saveButton()).toBeDisabled();
    expect(puts(api)).toHaveLength(0);
  });

  it('removes the destination with url null', async () => {
    const api = setup({
      'PUT /api/settings/webhook': () => json(settings({ configured: false, destination_redacted: null, adapter: null })),
    });
    await screen.findByText('https://webhook.site/…1234');
    fireEvent.change(secretInput(), { target: { value: SECRET } });
    fireEvent.click(screen.getByRole('button', { name: 'Remove destination' }));
    await waitFor(() => expect(puts(api)).toHaveLength(1));
    expect(JSON.parse(puts(api)[0].init.body)).toEqual({ url: null, enabled: true });
    expect(await screen.findByRole('status')).toHaveTextContent('Destination removed');
  });
});
