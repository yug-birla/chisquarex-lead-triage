import { Navigate, Route, Routes } from 'react-router-dom';
import AppShell from './components/AppShell.jsx';
import LeadDetailPage from './pages/LeadDetailPage.jsx';
import LeadIntakePage from './pages/LeadIntakePage.jsx';
import LeadManagementPage from './pages/LeadManagementPage.jsx';
import OverviewPage from './pages/OverviewPage.jsx';
import SettingsPage from './pages/SettingsPage.jsx';

export { NAV_ITEMS } from './components/AppShell.jsx';

// The live URL lands directly on the working dashboard; there is no login (PS §3).
export default function App() {
  return (
    <AppShell>
      <Routes>
        <Route path="/" element={<Navigate to="/overview" replace />} />
        <Route path="/overview" element={<OverviewPage />} />
        <Route path="/leads" element={<LeadManagementPage />} />
        <Route path="/leads/:leadId" element={<LeadDetailPage />} />
        <Route path="/intake" element={<LeadIntakePage />} />
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="*" element={<Navigate to="/overview" replace />} />
      </Routes>
    </AppShell>
  );
}
