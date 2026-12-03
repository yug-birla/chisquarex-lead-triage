import { createClient } from '@supabase/supabase-js';
import { APP_MODE } from './appMode.js';

// Public, build-time values only: the project URL and the *publishable* (anon) key, which is
// designed to be shipped to browsers. Never put a service-role/secret key in VITE_* variables.
const url = import.meta.env.VITE_SUPABASE_URL;
const publishableKey = import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY;

// The evaluation build never creates an auth client, even if the variables are present.
export const authConfigured = APP_MODE !== 'evaluation' && Boolean(url && publishableKey);

// supabase-js keeps the user's own session (short-lived access token + rotating refresh token)
// so a refresh or a new tab restores it; signing in on another device yields its own session
// for the same account, and the backend serves the same workspace to both.
export const supabase = authConfigured
  ? createClient(url, publishableKey, {
      auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true, flowType: 'pkce' },
    })
  : null;
