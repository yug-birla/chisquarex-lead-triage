import { useCallback, useEffect, useRef, useState } from 'react';

/**
 * Runs `load(signal)` whenever `deps` change. Returns { data, error, loading, reload }.
 * Stale responses from superseded requests are ignored.
 */
export function useApi(load, deps) {
  const [state, setState] = useState({ data: null, error: null, loading: true });
  const runId = useRef(0);
  const loadRef = useRef(load);
  loadRef.current = load;

  const run = useCallback(() => {
    const id = ++runId.current;
    const controller = new AbortController();
    setState((s) => ({ ...s, loading: true, error: null }));
    loadRef
      .current(controller.signal)
      .then((data) => {
        if (runId.current === id) setState({ data, error: null, loading: false });
      })
      .catch((error) => {
        if (runId.current === id && !controller.signal.aborted) {
          setState((s) => ({ data: s.data, error, loading: false }));
        }
      });
    return controller;
  }, []);

  useEffect(() => {
    const controller = run();
    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  return { ...state, reload: run };
}
