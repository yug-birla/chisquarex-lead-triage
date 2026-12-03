import { render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { AuthProvider } from '../lib/auth.jsx';

export const TEST_USER = { id: '11111111-1111-4111-8111-111111111111', email: 'owner@example.test' };
export const TEST_WORKSPACE = { id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', name: "owner's workspace", role: 'owner' };
export const ME = { user: TEST_USER, workspaces: [TEST_WORKSPACE], active_workspace_id: TEST_WORKSPACE.id };

/** Minimal stand-in for the supabase-js auth client (no network, no storage). */
export function fakeAuthClient({ signedIn = true, token = 'test-access-token' } = {}) {
  let session = signedIn ? { access_token: token, user: TEST_USER } : null;
  const listeners = new Set();
  const emit = (event) => listeners.forEach((cb) => cb(event, session));
  const client = {
    auth: {
      getSession: vi.fn(async () => ({ data: { session } })),
      refreshSession: vi.fn(async () => ({ data: { session } })),
      onAuthStateChange: vi.fn((cb) => {
        listeners.add(cb);
        return { data: { subscription: { unsubscribe: () => listeners.delete(cb) } } };
      }),
      signOut: vi.fn(async () => {
        session = null;
        emit('SIGNED_OUT');
      }),
      signInWithPassword: vi.fn(async ({ email }) => {
        session = { access_token: token, user: { ...TEST_USER, email } };
        emit('SIGNED_IN');
        return { data: { session }, error: null };
      }),
      signUp: vi.fn(async () => ({ data: { session: null }, error: null })),
      resetPasswordForEmail: vi.fn(async () => ({ data: {}, error: null })),
      updateUser: vi.fn(async () => ({ data: {}, error: null })),
    },
  };
  return client;
}

export function renderWithAuth(ui, { path = '/', client = fakeAuthClient() } = {}) {
  const result = render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider client={client}>{ui}</AuthProvider>
    </MemoryRouter>,
  );
  return { ...result, client };
}
