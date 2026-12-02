import { useCallback, useEffect, useRef, useState } from 'react';
import { getHealth } from './api.js';

/**
 * Cold-start awareness (plan §14.4). Render Free sleeps after ~15 min idle and needs up to
 * ~60 s to wake. Status: 'checking' -> 'online', or 'waking' while retrying, or 'offline'
 * after the wake budget is exhausted (the user can retry).
 */
export const STATUS_DEFAULTS = {
  slowAfterMs: 2500, // show the waking banner if the first check is slow
  retryEveryMs: 5000,
  wakeBudgetMs: 90000,
  attemptTimeoutMs: 15000,
};

export function useApiStatus({ check = getHealth, ...overrides } = {}) {
  const timing = { ...STATUS_DEFAULTS, ...overrides };
  const [status, setStatus] = useState('checking');
  const [attempt, setAttempt] = useState(0);
  const run = useRef(0);
  const timingRef = useRef(timing);
  const checkRef = useRef(check);

  const start = useCallback(() => {
    const runId = ++run.current;
    const { slowAfterMs, retryEveryMs, wakeBudgetMs, attemptTimeoutMs } = timingRef.current;
    const startedAt = Date.now();
    let retryTimer;
    setStatus('checking');
    setAttempt(0);
    const slowTimer = setTimeout(() => {
      if (run.current === runId) setStatus((s) => (s === 'checking' ? 'waking' : s));
    }, slowAfterMs);

    const tryOnce = async (n) => {
      if (run.current !== runId) return;
      setAttempt(n);
      try {
        await checkRef.current({ timeoutMs: attemptTimeoutMs });
        if (run.current !== runId) return;
        clearTimeout(slowTimer);
        setStatus('online');
      } catch {
        if (run.current !== runId) return;
        if (Date.now() - startedAt + retryEveryMs > wakeBudgetMs) {
          clearTimeout(slowTimer);
          setStatus('offline');
          return;
        }
        setStatus('waking');
        retryTimer = setTimeout(() => tryOnce(n + 1), retryEveryMs);
      }
    };
    tryOnce(1);
    return () => {
      clearTimeout(slowTimer);
      clearTimeout(retryTimer);
    };
  }, []);

  useEffect(() => {
    const cleanup = start();
    return () => {
      run.current += 1; // cancel in-flight attempts
      cleanup();
    };
  }, [start]);

  return { status, attempt, retry: start };
}
