// Only the public API base URL is exposed to the browser. Never put secrets in VITE_* variables.
export const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000').replace(
  /\/+$/,
  '',
);
