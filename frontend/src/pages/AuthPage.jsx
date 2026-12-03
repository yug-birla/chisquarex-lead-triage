import { useState } from 'react';
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom';
import Brand from '../components/Brand.jsx';
import { useAuth } from '../lib/auth.jsx';

const COPY = {
  login: { title: 'Sign in', submit: 'Sign in', busy: 'Signing in…' },
  signup: { title: 'Create your account', submit: 'Create account', busy: 'Creating…' },
  forgot: { title: 'Reset your password', submit: 'Send reset link', busy: 'Sending…' },
};

/**
 * Only same-origin, app-relative paths may be returned to after sign-in. Rejects
 * protocol-relative ("//evil.example"), backslash ("/\evil") and absolute URLs, closing the
 * React Router v6 open-redirect class (GHSA for react-router < 7) for this flow.
 */
export function safeRedirect(from) {
  if (typeof from !== 'string' || !from.startsWith('/') || from.startsWith('//')
      || from.includes('\\') || /[\u0000-\u001f]/.test(from)) { // eslint-disable-line no-control-regex
    return '/app';
  }
  // Signed-in users land in their own workspace, never back on the public evaluation pages.
  return from === '/app' || from.startsWith('/app/') || from.startsWith('/app?') ? from : '/app';
}

function origin() {
  return typeof window !== 'undefined' ? window.location.origin : '';
}

export default function AuthPage({ mode = 'login' }) {
  const auth = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  const copy = COPY[mode];
  const destination = safeRedirect(location.state?.from);

  if (auth.status === 'ready') return <Navigate to={destination} replace />;

  if (auth.status === 'unconfigured') {
    return (
      <AuthFrame title="Sign-in unavailable">
        <p className="auth-note">Authentication is not configured for this deployment.</p>
      </AuthFrame>
    );
  }

  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const { client } = auth;
      if (mode === 'login') {
        const { error: err } = await client.auth.signInWithPassword({ email, password });
        if (err) throw err;
        navigate(destination, { replace: true });
      } else if (mode === 'signup') {
        const { data, error: err } = await client.auth.signUp({
          email, password, options: { emailRedirectTo: `${origin()}/app` },
        });
        if (err) throw err;
        if (!data.session) setNotice('Check your email to confirm your account, then sign in.');
      } else {
        const { error: err } = await client.auth.resetPasswordForEmail(email, {
          redirectTo: `${origin()}/reset-password`,
        });
        if (err) throw err;
        setNotice('If an account exists for that email, a reset link is on its way.');
      }
    } catch (err) {
      // Supabase messages are user-facing ("Invalid login credentials", ...); no secrets.
      setError(err?.message || 'Something went wrong. Try again.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthFrame title={copy.title}>
      <form className="auth-form" onSubmit={submit} noValidate>
        <label className="field">
          <span className="field-label">Email</span>
          <input className="input" type="email" autoComplete="email" required value={email}
            onChange={(e) => setEmail(e.target.value)} />
        </label>
        {mode !== 'forgot' && (
          <label className="field">
            <span className="field-label">Password</span>
            <input className="input" type="password" required minLength={8} value={password}
              autoComplete={mode === 'signup' ? 'new-password' : 'current-password'}
              onChange={(e) => setPassword(e.target.value)} />
          </label>
        )}
        {error && <p className="field-error auth-error" role="alert">{error}</p>}
        {notice && <p className="auth-note" role="status">{notice}</p>}
        <button type="submit" className="btn btn-primary" disabled={busy || !email || (mode !== 'forgot' && !password)}>
          {busy ? copy.busy : copy.submit}
        </button>
      </form>
      <nav className="auth-links" aria-label="Account">
        {mode !== 'login' && <Link to="/login">Already have an account? Sign in</Link>}
        {mode !== 'signup' && <Link to="/signup">New here? Create an account</Link>}
        {mode === 'login' && <Link to="/forgot-password">Forgot your password?</Link>}
      </nav>
    </AuthFrame>
  );
}

export function ResetPasswordPage() {
  const auth = useAuth();
  const navigate = useNavigate();
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  if (auth.status === 'unconfigured') return <Navigate to="/login" replace />;
  const hasSession = Boolean(auth.session);

  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    const { error: err } = await auth.client.auth.updateUser({ password });
    setBusy(false);
    if (err) setError(err.message);
    else navigate('/app', { replace: true });
  }

  return (
    <AuthFrame title="Choose a new password">
      {!hasSession ? (
        <p className="auth-note">Open the reset link from your email to continue. <Link to="/forgot-password">Send a new link</Link></p>
      ) : (
        <form className="auth-form" onSubmit={submit}>
          <label className="field">
            <span className="field-label">New password</span>
            <input className="input" type="password" required minLength={8} autoComplete="new-password" value={password}
              onChange={(e) => setPassword(e.target.value)} />
          </label>
          {error && <p className="field-error auth-error" role="alert">{error}</p>}
          <button type="submit" className="btn btn-primary" disabled={busy || password.length < 8}>
            {busy ? 'Saving…' : 'Save password'}
          </button>
        </form>
      )}
    </AuthFrame>
  );
}

function AuthFrame({ title, children }) {
  return (
    <div className="auth-wrap">
      <section className="auth-card" aria-labelledby="auth-title">
        <Brand />
        <h1 id="auth-title">{title}</h1>
        {children}
      </section>
    </div>
  );
}
