import { createContext, useContext } from 'react';
import { Link } from 'react-router-dom';
import { setApiMode } from './api.js';

/**
 * M15.1: the same dashboard pages serve two isolated modes.
 * - public:   mounted at "/", no sign-in. API calls are sent WITHOUT credentials, so the server
 *             binds them to its single evaluation workspace (the browser never names one).
 * - customer: mounted at "/app", behind sign-in. API calls carry the Supabase access token and
 *             the selected workspace, which the server re-checks against membership.
 */
const ModeContext = createContext({ mode: 'customer', base: '' });

export const PUBLIC_BASE = '';
export const CUSTOMER_BASE = '/app';

export function ModeProvider({ mode, children }) {
  // Set synchronously during render: child pages start fetching in their own effects, which
  // run before any effect of this provider would.
  setApiMode(mode);
  const base = mode === 'public' ? PUBLIC_BASE : CUSTOMER_BASE;
  return <ModeContext.Provider value={{ mode, base }}>{children}</ModeContext.Provider>;
}

export function useMode() {
  return useContext(ModeContext);
}

/** Returns a function mapping an in-app path ("/leads/1") into the current mode's routes. */
export function useAppPath() {
  const { base } = useContext(ModeContext);
  return (path) => `${base}${path}`;
}

/** A react-router Link whose absolute in-app paths follow the current mode ("/" or "/app"). */
export function AppLink({ to, ...props }) {
  const { base } = useContext(ModeContext);
  const target = typeof to === 'string' && to.startsWith('/') ? `${base}${to === '/' ? '' : to}` || '/' : to;
  return <Link to={target} {...props} />;
}
