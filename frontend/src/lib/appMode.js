/**
 * Build-time deployment mode (M15.2), fixed when the bundle is built:
 * - "evaluation": the assignment's open-access build. No sign-in or sign-up experience at all;
 *   only the public dashboard backed by the server's evaluation workspace. No Supabase client
 *   is created, so no session can exist or be sent.
 * - "saas" (default): public evaluation pages at "/" plus Supabase Auth and private "/app".
 */
export const APP_MODE = import.meta.env.VITE_APP_MODE === 'evaluation' ? 'evaluation' : 'saas';
export const isEvaluationBuild = (mode = APP_MODE) => mode === 'evaluation';
