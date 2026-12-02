import { NavLink } from 'react-router-dom';
import Brand from './Brand.jsx';
import ApiStatusBanner from './ApiStatusBanner.jsx';
import { IntakeIcon, LeadsIcon, OverviewIcon, SettingsIcon } from './Icons.jsx';

// PD-01: four top-level areas.
export const NAV_ITEMS = [
  { to: '/overview', label: 'Overview', Icon: OverviewIcon },
  { to: '/leads', label: 'Lead Management', Icon: LeadsIcon },
  { to: '/intake', label: 'Lead Intake', Icon: IntakeIcon },
  { to: '/settings', label: 'Settings', Icon: SettingsIcon },
];

export default function AppShell({ children }) {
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
          <span>Evaluation instance. Use synthetic data only.</span>
          <span>v0.1.0</span>
        </div>
      </aside>
      <div className="main">
        <ApiStatusBanner />
        <main className="page" id="content">
          {children}
        </main>
      </div>
    </div>
  );
}
