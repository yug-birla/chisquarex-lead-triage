import { NavLink } from 'react-router-dom';
import Brand from './Brand.jsx';
import { ApiStatusNotice } from './ApiStatusBanner.jsx';
import { useApiStatus } from '../lib/useApiStatus.js';
import { IntakeIcon, LeadsIcon, OverviewIcon, SettingsIcon } from './Icons.jsx';

// PD-01: four top-level areas.
export const NAV_ITEMS = [
  { to: '/overview', label: 'Overview', Icon: OverviewIcon },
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

export default function AppShell({ children }) {
  const api = useApiStatus();
  const [state, title, detail] = RAIL_STATUS[api.status] || RAIL_STATUS.checking;
  return (
    <div className="shell">
      <aside className="rail">
        <Brand />
        <nav className="rail-nav" aria-label="Main">
          {NAV_ITEMS.map(({ to, label, Icon }) => (
            <NavLink key={to} to={to} className="rail-link">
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
          <span>Evaluation instance. Use synthetic data only.</span>
          <span>v0.1.0</span>
        </div>
      </aside>
      <div className="main">
        <ApiStatusNotice {...api} />
        <main className="page" id="content">
          {children}
        </main>
      </div>
    </div>
  );
}
