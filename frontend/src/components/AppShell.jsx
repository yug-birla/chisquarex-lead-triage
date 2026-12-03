import { Link, NavLink } from 'react-router-dom';
import Brand from './Brand.jsx';
import { ApiStatusNotice } from './ApiStatusBanner.jsx';
import { useApiStatus } from '../lib/useApiStatus.js';
import { useAuth } from '../lib/auth.jsx';
import { useMode } from '../lib/mode.jsx';
import { IntakeIcon, LeadsIcon, OverviewIcon, SettingsIcon } from './Icons.jsx';

// PD-01: four top-level areas.
export const NAV_ITEMS = [
  { to: '/', label: 'Overview', Icon: OverviewIcon, end: true },
  { to: '/leads', label: 'Lead Management', Icon: LeadsIcon },
  { to: '/intake', label: 'Lead Intake', Icon: IntakeIcon },
  { to: '/settings', label: 'Settings', Icon: SettingsIcon },
];

const RAIL_STATUS = {
  checking: ['checking', 'Checking API…', 'Contacting the backend'],
  online: ['online', 'API online', 'Health check passed'],
  waking: ['waking', 'API waking up', 'Free hosting sleeps when idle'],
  offline: ['offline', 'API unreachable', 'Health check failed'],
};

export default function AppShell({ children, showSignIn = true }) {
  const api = useApiStatus();
  const { mode, base } = useMode();
  const [state, title, detail] = RAIL_STATUS[api.status] || RAIL_STATUS.checking;
  return (
    <div className="shell">
      <aside className="rail">
        <Brand />
        <nav className="rail-nav" aria-label="Main">
          {NAV_ITEMS.map(({ to, label, Icon, end }) => (
            <NavLink key={to} to={to === '/' ? base || '/' : `${base}${to}`} end={end} className="rail-link">
              <Icon />
              <span>{label}</span>
            </NavLink>
          ))}
        </nav>
        <div className="rail-foot">
          <div className="rail-status" role="status" aria-live="polite">
            <span className="health-dot" data-state={state}>{title}</span>
            <span>{detail}</span>
          </div>
          {mode === 'public' ? <PublicAccountBox showSignIn={showSignIn} /> : <AccountBox />}
          <span>v0.1.0</span>
        </div>
      </aside>
      <div className="main">
        {mode === 'public' && <EvaluationNotice showSignIn={showSignIn} />}
        <ApiStatusNotice {...api} />
        <main className="page" id="content">
          {children}
        </main>
      </div>
    </div>
  );
}

// M15.1: the public dashboard is one shared demo workspace.
function EvaluationNotice({ showSignIn }) {
  return (
    <div className="banner banner-info eval-notice" role="note" aria-label="Public evaluation workspace">
      <strong>Public evaluation workspace.</strong> Everything here is shared with every visitor.
      Do not enter real customer or other sensitive information.
      {showSignIn && <> <Link to="/login">Sign in</Link> for a private workspace.</>}
    </div>
  );
}

function PublicAccountBox({ showSignIn }) {
  return (
    <div className="account-box" aria-label="Account">
      <span>Shared evaluation workspace</span>
      {showSignIn && <Link className="btn btn-sm" to="/login">Sign in</Link>}
    </div>
  );
}

function AccountBox() {
  const auth = useAuth();
  if (!auth.user) return null;
  return (
    <div className="account-box" aria-label="Account">
      <span className="account-email" title={auth.user.email || ''}>{auth.user.email || 'Signed in'}</span>
      {auth.workspaces.length > 1 ? (
        <select className="select" aria-label="Workspace" value={auth.workspaceId || ''}
          onChange={(e) => auth.selectWorkspace(e.target.value)}>
          {auth.workspaces.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}
        </select>
      ) : (
        <span>{auth.workspace?.name}{auth.workspace ? ` · ${auth.workspace.role}` : ''}</span>
      )}
      <button type="button" className="btn btn-sm" onClick={auth.signOut}>Sign out</button>
    </div>
  );
}
