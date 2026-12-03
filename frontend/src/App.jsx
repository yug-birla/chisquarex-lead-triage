import { Suspense, lazy } from 'react';
import { Navigate, Route, Routes } from 'react-router-dom';
import AppShell from './components/AppShell.jsx';
import { setAnonymousOnly } from './lib/api.js';
import { APP_MODE } from './lib/appMode.js';
import { RequireAuth } from './lib/auth.jsx';
import { ModeProvider } from './lib/mode.jsx';
import LeadDetailPage from './pages/LeadDetailPage.jsx';
import LeadIntakePage from './pages/LeadIntakePage.jsx';
import LeadManagementPage from './pages/LeadManagementPage.jsx';
import OverviewPage from './pages/OverviewPage.jsx';
import SettingsPage from './pages/SettingsPage.jsx';

export { NAV_ITEMS } from './components/AppShell.jsx';

// Vite replaces import.meta.env.VITE_APP_MODE with a literal at build time, so in the evaluation
// build these resolve to null and the sign-in/sign-up screens are not even in the bundle.
const EVALUATION_BUILD = import.meta.env.VITE_APP_MODE === 'evaluation';
const AuthPage = EVALUATION_BUILD ? null : lazy(() => import('./pages/AuthPage.jsx'));
const ResetPasswordPage = EVALUATION_BUILD
  ? null
  : lazy(() => import('./pages/AuthPage.jsx').then((m) => ({ default: m.ResetPasswordPage })));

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

function PublicDashboard({ showSignIn }) {
  return (
    <ModeProvider mode="public">
      <AppShell showSignIn={showSignIn}>
        <DashboardRoutes home="/" />
      </AppShell>
    </ModeProvider>
  );
}

// Two build configurations (VITE_APP_MODE, lib/appMode.js):
// - evaluation: the assignment's open-access deployment. Only the public dashboard exists; any
//   other path (including /login, /signup, /reset-password, /app) falls back to "/".
// - saas: "/" public evaluation pages, plus sign-in and the private "/app" (sign-in and
//   workspace membership enforced by the API and RLS; this guard only decides what to render).
export default function App({ appMode = APP_MODE }) {
  // Evaluation build: no request can carry a session or workspace header.
  setAnonymousOnly(appMode === 'evaluation' || !AuthPage);
  if (appMode === 'evaluation' || !AuthPage) {
    return (
      <Routes>
        <Route path="/*" element={<PublicDashboard showSignIn={false} />} />
      </Routes>
    );
  }
  return (
    <Suspense fallback={null}>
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
      <Route path="/*" element={<PublicDashboard showSignIn />} />
    </Routes>
    </Suspense>
  );
}
