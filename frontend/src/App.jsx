import { Navigate, Route, Routes } from 'react-router-dom';
import AppShell from './components/AppShell.jsx';
import { RequireAuth } from './lib/auth.jsx';
import AuthPage, { ResetPasswordPage } from './pages/AuthPage.jsx';
import LeadDetailPage from './pages/LeadDetailPage.jsx';
import LeadIntakePage from './pages/LeadIntakePage.jsx';
import LeadManagementPage from './pages/LeadManagementPage.jsx';
import OverviewPage from './pages/OverviewPage.jsx';
import SettingsPage from './pages/SettingsPage.jsx';

export { NAV_ITEMS } from './components/AppShell.jsx';

// M15: every dashboard route requires a signed-in workspace member. Authorization is enforced
// by the API and the database (RLS); this guard only decides what to render.
export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<AuthPage mode="login" />} />
      <Route path="/signup" element={<AuthPage mode="signup" />} />
      <Route path="/forgot-password" element={<AuthPage mode="forgot" />} />
      <Route path="/reset-password" element={<ResetPasswordPage />} />
      <Route
        path="*"
        element={
          <RequireAuth>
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
          </RequireAuth>
        }
      />
    </Routes>
  );
}
