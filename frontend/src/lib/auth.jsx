import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { Navigate, useLocation } from 'react-router-dom';
import { configureSession, getMe, setActiveWorkspace } from './api.js';
import { authConfigured, supabase as defaultClient } from './supabase.js';

const AuthContext = createContext(null);
const WORKSPACE_KEY = 'lt.activeWorkspace'; // a preference only; the server re-checks membership

function readPreferredWorkspace() {
  try {
    return window.localStorage.getItem(WORKSPACE_KEY);
  } catch {
    return null;
  }
}

function writePreferredWorkspace(id) {
  try {
    if (id) window.localStorage.setItem(WORKSPACE_KEY, id);
    else window.localStorage.removeItem(WORKSPACE_KEY);
  } catch {
    /* storage unavailable: fine */
  }
}

/**
 * status: 'loading' | 'signed_out' | 'ready' | 'error' | 'unconfigured'
 */
export function AuthProvider({ children, client = defaultClient }) {
  const [status, setStatus] = useState(client ? 'loading' : 'unconfigured');
  const [session, setSession] = useState(null);
  const [account, setAccount] = useState(null); // { user, workspaces }
  const [workspaceId, setWorkspaceIdState] = useState(null);
  const [error, setError] = useState(null);
  const sessionRef = useRef(null);

  const signOut = useCallback(async () => {
    setActiveWorkspace(null);
    setAccount(null);
    setWorkspaceIdState(null);
    if (client) await client.auth.signOut().catch(() => {});
    sessionRef.current = null;
    setSession(null);
    setStatus('signed_out');
  }, [client]);

  useEffect(() => {
    if (!client) return undefined;
    configureSession({
      getToken: async () => {
        const { data } = await client.auth.getSession();
        return data.session?.access_token ?? null;
      },
      refresh: async () => {
        const { data } = await client.auth.refreshSession();
        return data.session?.access_token ?? null;
      },
      onUnauthorized: () => {
        // Token rejected even after a refresh: the session is over (revoked/expired).
        signOut();
      },
    });
    let active = true;
    client.auth.getSession().then(({ data }) => {
      if (!active) return;
      sessionRef.current = data.session;
      setSession(data.session);
      if (!data.session) setStatus('signed_out');
    });
    const { data: sub } = client.auth.onAuthStateChange((_event, next) => {
      sessionRef.current = next;
      setSession(next);
      if (!next) {
        setAccount(null);
        setActiveWorkspace(null);
        setStatus('signed_out');
      }
    });
    return () => {
      active = false;
      sub?.subscription?.unsubscribe();
    };
  }, [client, signOut]);

  const userId = session?.user?.id ?? null;
  useEffect(() => {
    if (!userId) return undefined;
    let cancelled = false;
    setStatus('loading');
    getMe()
      .then((me) => {
        if (cancelled) return;
        const preferred = readPreferredWorkspace();
        const chosen = me.workspaces.find((w) => w.id === preferred)?.id ?? me.active_workspace_id;
        setActiveWorkspace(chosen);
        setWorkspaceIdState(chosen);
        setAccount(me);
        setError(null);
        setStatus('ready');
      })
      .catch((err) => {
        if (cancelled) return;
        setError(err);
        setStatus(err?.status === 401 ? 'signed_out' : 'error');
      });
    return () => {
      cancelled = true;
    };
  }, [userId]);

  const selectWorkspace = useCallback((id) => {
    setActiveWorkspace(id);
    writePreferredWorkspace(id);
    setWorkspaceIdState(id);
  }, []);

  const reloadAccount = useCallback(async () => {
    const me = await getMe();
    setAccount(me);
    return me;
  }, []);

  const value = useMemo(() => {
    const workspace = account?.workspaces.find((w) => w.id === workspaceId) ?? null;
    return {
      status, error, client, session, user: account?.user ?? null, workspaces: account?.workspaces ?? [],
      workspace, workspaceId, selectWorkspace, reloadAccount, signOut,
    };
  }, [status, error, client, session, account, workspaceId, selectWorkspace, reloadAccount, signOut]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used inside <AuthProvider>');
  return ctx;
}

/** Route guard: signed-out users go to /login (remembering where they were going). */
export function RequireAuth({ children }) {
  const auth = useAuth();
  const location = useLocation();
  if (auth.status === 'unconfigured') return <Navigate to="/login" replace />;
  if (auth.status === 'signed_out') {
    return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />;
  }
  if (auth.status !== 'ready') {
    return (
      <div className="auth-wrap" role="status" aria-live="polite">
        {auth.status === 'error'
          ? <p>Could not load your workspace. {auth.error?.message} <button type="button" className="btn btn-sm" onClick={() => window.location.reload()}>Retry</button></p>
          : <p>Loading your workspace…</p>}
      </div>
    );
  }
  // Remount the dashboard when the workspace changes so no data from another workspace lingers.
  return <div key={auth.workspaceId} style={{ display: 'contents' }}>{children}</div>;
}

export { authConfigured };
