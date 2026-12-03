import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import App from './App.jsx';
import { AuthProvider } from './lib/auth.jsx';
import { APP_MODE } from './lib/appMode.js';
import './styles.css';
import './styles/layout.css';
import './styles/components.css';
import './styles/pages.css';

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <BrowserRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      {/* The evaluation build has no auth client at all (no session, no sign-in). */}
      <AuthProvider {...(APP_MODE === 'evaluation' ? { client: null } : {})}>
        <App />
      </AuthProvider>
    </BrowserRouter>
  </StrictMode>,
);
