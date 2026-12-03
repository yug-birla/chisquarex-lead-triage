import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import { getStreamTicket } from './api.js';
import { API_BASE_URL } from './config.js';

/**
 * Live batch progress over Server-Sent Events (plan §8).
 *
 * The server is the source of truth: `batch.snapshot` replaces the whole state, and every
 * other event carries the per-batch sequence number as its SSE id. The reducer applies an
 * event only if its id is exactly lastSeq + 1, so duplicates (id <= lastSeq) are ignored and a
 * gap (id > lastSeq + 1) triggers a resync from the last applied id. Progress numbers always
 * come from server counters; nothing is estimated on the client.
 */

export const STREAM_EVENTS = [
  'batch.snapshot', 'batch.started', 'row.processing', 'row.completed', 'row.failed',
  'batch.progress', 'batch.completed', 'batch.error',
];
export const TERMINAL_EVENTS = new Set(['batch.completed', 'batch.error']);
export const TERMINAL_STATUSES = new Set(['COMPLETED', 'FAILED']);
export const RECONNECT_DELAYS_MS = [1000, 2000, 5000, 10000, 15000];

export const initialStreamState = {
  batch: null, // summary fields (GET /api/batches/{id} shape)
  rows: {}, // by row_number
  lastSeq: null, // id of the last applied snapshot/event; null before the first snapshot
  needsResync: false,
};

function progressToCounters(p) {
  return {
    queued_rows: p.queued, processing_rows: p.processing, completed_rows: p.completed,
    failed_rows: p.failed, invalid_rows: p.invalid, duplicate_rows: p.duplicate,
    total_rows: p.total, valid_rows: p.total - p.invalid,
  };
}

function deriveStatus(batch) {
  if (batch.status === 'FAILED') return 'FAILED';
  if (batch.queued_rows + batch.processing_rows === 0) return 'COMPLETED';
  if (batch.processing_rows > 0 || batch.completed_rows + batch.failed_rows > 0) return 'PROCESSING';
  return batch.status === 'PROCESSING' ? 'PROCESSING' : 'QUEUED';
}

function patchRow(rows, rowNumber, patch) {
  const prev = rows[rowNumber] || { row_number: rowNumber };
  return { ...rows, [rowNumber]: { ...prev, ...patch } };
}

function indexRows(list) {
  const rows = {};
  for (const r of list || []) rows[r.row_number] = r;
  return rows;
}

function applyEvent(state, type, data) {
  let { batch, rows } = state;
  switch (type) {
    case 'batch.started':
      batch = { ...batch, total_rows: data.total_rows, valid_rows: data.valid_rows,
        invalid_rows: data.invalid_rows };
      break;
    case 'row.processing':
      rows = patchRow(rows, data.row_number, {
        batch_row_id: data.batch_row_id, status: 'PROCESSING', attempt: data.attempt,
        error_code: null, error_message: null,
      });
      break;
    case 'row.completed':
      rows = patchRow(rows, data.row_number, {
        batch_row_id: data.batch_row_id, status: 'COMPLETED', error_code: null,
        error_message: null, lead_id: data.lead_id, submission_id: data.submission_id,
        lead_status: data.lead_status, processing_status: data.processing_status ?? 'COMPLETED',
        is_duplicate: Boolean(data.duplicate), routing_reason: data.routing_reason,
      });
      break;
    case 'row.failed': {
      // attempt 0 = rejected by validation at upload; never processed.
      const status = data.attempt === 0 ? 'INVALID' : data.retryable ? 'QUEUED' : 'FAILED';
      rows = patchRow(rows, data.row_number, {
        batch_row_id: data.batch_row_id, status, error_code: data.error_code,
        error_message: data.error_message, attempt: data.attempt,
      });
      break;
    }
    case 'batch.progress':
      batch = { ...batch, ...progressToCounters(data) };
      batch = { ...batch, status: deriveStatus(batch) };
      break;
    case 'batch.completed': {
      const { completed_at: completedAt, ...counters } = data;
      batch = { ...batch, ...counters, status: 'COMPLETED', completed_at: completedAt };
      break;
    }
    case 'batch.error':
      batch = { ...batch, status: 'FAILED', error_code: data.code, error_message: data.message };
      break;
    default:
      return state;
  }
  return { ...state, batch, rows };
}

/** Pure reducer: idempotent and order-safe by sequence number. */
export function batchStreamReducer(state, action) {
  switch (action.type) {
    case 'snapshot': {
      const { batch, rows } = action.data;
      return { batch: { ...batch, batch_id: batch.batch_id || batch.id }, rows: indexRows(rows),
        lastSeq: action.seq, needsResync: false };
    }
    case 'detail': {
      // Manual REST refresh: authoritative state, but without a sequence number. The stream
      // is reopened without a cursor afterwards, and its snapshot re-establishes lastSeq.
      const { rows, ...batch } = action.data;
      return { batch, rows: indexRows(rows), lastSeq: null, needsResync: false };
    }
    case 'event': {
      if (state.lastSeq === null || action.seq <= state.lastSeq) return state; // duplicate / pre-snapshot
      if (action.seq !== state.lastSeq + 1) return { ...state, needsResync: true }; // gap
      return { ...applyEvent(state, action.eventType, action.data), lastSeq: action.seq, needsResync: false };
    }
    case 'reset':
      return initialStreamState;
    default:
      return state;
  }
}

export function eventsUrl(batchId, lastSeq, ticket) {
  const base = `${API_BASE_URL}/api/batches/${encodeURIComponent(batchId)}/events`;
  const params = new URLSearchParams();
  if (lastSeq !== null && lastSeq !== undefined) params.set('last_event_id', String(lastSeq));
  // M15: EventSource cannot send Authorization; a short-lived ticket bound to this batch,
  // workspace and user is obtained with the session token right before connecting.
  if (ticket) params.set('ticket', ticket);
  const qs = params.toString();
  return qs ? `${base}?${qs}` : base;
}

async function defaultTicket(batchId) {
  return (await getStreamTicket(batchId)).ticket;
}

/** Ordered per-row list for rendering. */
export function rowList(state) {
  return Object.values(state.rows).sort((a, b) => a.row_number - b.row_number);
}

/**
 * Connect to the batch event stream and keep `state` current.
 *
 * connection: 'connecting' | 'live' | 'reconnecting' | 'closed' (terminal; stream finished)
 *             | 'unsupported' (no EventSource: manual refresh only)
 */
export function useBatchStream(batchId, { EventSourceImpl, getTicket = defaultTicket } = {}) {
  const [state, dispatch] = useReducer(batchStreamReducer, initialStreamState);
  const [connection, setConnection] = useState('connecting');
  const [attempts, setAttempts] = useState(0);
  const stateRef = useRef(state);
  stateRef.current = state;
  const sourceRef = useRef(null);
  const timerRef = useRef(null);
  const failuresRef = useRef(0);
  const stoppedRef = useRef(false);
  const generationRef = useRef(0);

  const close = useCallback(() => {
    clearTimeout(timerRef.current);
    timerRef.current = null;
    if (sourceRef.current) {
      sourceRef.current.close();
      sourceRef.current = null;
    }
  }, []);

  const open = useCallback((cursor) => {
    close();
    const ES = EventSourceImpl || (typeof window !== 'undefined' ? window.EventSource : undefined);
    if (!ES) {
      setConnection('unsupported');
      return;
    }
    stoppedRef.current = false;
    const generation = ++generationRef.current;
    Promise.resolve()
      .then(() => getTicket(batchId))
      .then((ticket) => {
        if (generationRef.current !== generation || stoppedRef.current) return; // superseded
        connect(ES, cursor, ticket);
      })
      .catch(() => {
        if (generationRef.current !== generation || stoppedRef.current) return;
        const delay = RECONNECT_DELAYS_MS[Math.min(failuresRef.current, RECONNECT_DELAYS_MS.length - 1)];
        failuresRef.current += 1;
        setAttempts((n) => n + 1);
        setConnection('reconnecting');
        timerRef.current = setTimeout(() => open(stateRef.current.lastSeq), delay);
      });
  }, [batchId, close, EventSourceImpl, getTicket]); // eslint-disable-line react-hooks/exhaustive-deps

  function connect(ES, cursor, ticket) {
    const source = new ES(eventsUrl(batchId, cursor, ticket));
    sourceRef.current = source;

    source.onopen = () => {
      failuresRef.current = 0;
      setConnection('live');
    };

    const finish = () => {
      stoppedRef.current = true;
      close();
      setConnection('closed');
    };

    const scheduleReopen = () => {
      // The browser gave up (HTTP error such as 429/503) or we detected a gap: reopen from
      // the last applied id ourselves, with backoff.
      close();
      const delay = RECONNECT_DELAYS_MS[Math.min(failuresRef.current, RECONNECT_DELAYS_MS.length - 1)];
      failuresRef.current += 1;
      setAttempts((n) => n + 1);
      setConnection('reconnecting');
      timerRef.current = setTimeout(() => open(stateRef.current.lastSeq), delay);
    };

    const handle = (eventType) => (msg) => {
      if (sourceRef.current !== source) return; // a stale source
      const seq = Number.parseInt(msg.lastEventId, 10);
      if (Number.isNaN(seq)) return;
      let data;
      try {
        data = JSON.parse(msg.data);
      } catch {
        return;
      }
      if (eventType === 'batch.snapshot') {
        dispatch({ type: 'snapshot', seq, data });
        stateRef.current = batchStreamReducer(stateRef.current, { type: 'snapshot', seq, data });
        if (TERMINAL_STATUSES.has(data.batch?.status)) finish();
        return;
      }
      const next = batchStreamReducer(stateRef.current, { type: 'event', seq, eventType, data });
      stateRef.current = next;
      dispatch({ type: 'event', seq, eventType, data });
      if (next.needsResync) {
        scheduleReopen();
        return;
      }
      if (TERMINAL_EVENTS.has(eventType) && next.lastSeq === seq) finish();
    };
    for (const name of STREAM_EVENTS) source.addEventListener(name, handle(name));

    source.onerror = () => {
      if (sourceRef.current !== source || stoppedRef.current) return;
      if (source.readyState === 2 /* CLOSED */) {
        scheduleReopen();
      } else {
        // CONNECTING: the browser retries by itself and sends Last-Event-ID.
        setConnection('reconnecting');
        setAttempts((n) => n + 1);
      }
    };
  }

  useEffect(() => {
    dispatch({ type: 'reset' });
    stateRef.current = initialStreamState;
    failuresRef.current = 0;
    setConnection('connecting');
    open(null);
    return close;
  }, [batchId, open, close]);

  /** Apply a REST detail response, then reopen the stream to re-sync from a fresh snapshot. */
  const applyDetail = useCallback((detail) => {
    dispatch({ type: 'detail', data: detail });
    stateRef.current = batchStreamReducer(stateRef.current, { type: 'detail', data: detail });
    if (TERMINAL_STATUSES.has(detail.status)) {
      stoppedRef.current = true;
      close();
      setConnection('closed');
      return;
    }
    failuresRef.current = 0;
    setConnection('connecting');
    open(null);
  }, [open, close]);

  return { state, connection, attempts, applyDetail };
}
