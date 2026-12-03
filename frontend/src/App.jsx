import { Navigate, Route, Routes } from 'react-router-dom';
import AppShell from './components/AppShell.jsx';
import { RequireAuth } from './lib/auth.jsx';
import { ModeProvider } from './lib/mode.jsx';
import AuthPage, { ResetPasswordPage } from './pages/AuthPage.jsx';
import LeadDetailPage from './pages/LeadDetailPage.jsx';
import LeadIntakePage from './pages/LeadIntakePage.jsx';
import LeadManagementPage from './pages/LeadManagementPage.jsx';
import OverviewPage from './pages/OverviewPage.jsx';
import SettingsPage from './pages/SettingsPage.jsx';

export { NAV_ITEMS } from './components/AppShell.jsx';

function DashboardRoutes({ home }) {
  return (
    <Routes>
      <Route index element={<OverviewPage />} />
      <Route path="overview" element={<Navigate to={home} replace />} />
      <Route path="leads" element={<LeadManagementPage />} />
      <Route path="leads/:leadId" element={<LeadDetailPage />} />
      <Route path="intake" element={<LeadIntakePage />} />
      <Route path="settings" element={<SettingsPage />} />
      <Route path="*" element={<Navigate to={home} replace />} />
    </Routes>
  );
}

// M15.1: two isolated modes share the dashboard pages.
// - "/"    public evaluation mode: no sign-in; the API serves only its evaluation workspace.
// - "/app" customer SaaS mode: sign-in and workspace membership required (API + RLS enforce it;
//          this guard only decides what to render).
export default function App() {
  return (
    <Routes>
      <Route path="/login" element={<AuthPage mode="login" />} />
      <Route path="/signup" element={<AuthPage mode="signup" />} />
      <Route path="/forgot-password" element={<AuthPage mode="forgot" />} />
      <Route path="/reset-password" element={<ResetPasswordPage />} />
      <Route
        path="/app/*"
        element={
          <RequireAuth>
            <ModeProvider mode="customer">
              <AppShell>
                <DashboardRoutes home="/app" />
              </AppShell>
            </ModeProvider>
          </RequireAuth>
        }
      />
      <Route
        path="/*"
        element={
          <ModeProvider mode="public">
            <AppShell>
              <DashboardRoutes home="/" />
            </AppShell>
          </ModeProvider>
        }
      />
    </Routes>
  );
}
