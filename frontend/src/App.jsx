import { NavLink, Navigate, Route, Routes } from 'react-router-dom';
import OverviewPage from './pages/OverviewPage.jsx';
import LeadManagementPage from './pages/LeadManagementPage.jsx';
import LeadIntakePage from './pages/LeadIntakePage.jsx';
import SettingsPage from './pages/SettingsPage.jsx';
import ApiStatusBanner from './components/ApiStatusBanner.jsx';

// PD-01: four top-level areas; the live URL lands directly on the dashboard (no login).
export const NAV_ITEMS = [
  { to: '/overview', label: 'Overview' },
  { to: '/leads', label: 'Lead Management' },
  { to: '/intake', label: 'Lead Intake' },
  { to: '/settings', label: 'Settings' },
];

export default function App() {
  return (
    <div className="app">
      <header className="app-header">
        <span className="brand">Lead Triage</span>
        <nav aria-label="Main">
          {NAV_ITEMS.map((item) => (
            <NavLink key={item.to} to={item.to}>
              {item.label}
            </NavLink>
          ))}
        </nav>
      </header>
      <ApiStatusBanner />
      <main className="app-main">
        <Routes>
          <Route path="/" element={<Navigate to="/overview" replace />} />
          <Route path="/overview" element={<OverviewPage />} />
          <Route path="/leads/*" element={<LeadManagementPage />} />
          <Route path="/intake" element={<LeadIntakePage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/overview" replace />} />
        </Routes>
      </main>
    </div>
  );
}
