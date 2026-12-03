import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import LeadIntakePage from './LeadIntakePage.jsx';
import { LEAD_ID, json, mockApi } from '../test/mockApi.js';
import { FakeEventSource } from '../test/fakeEventSource.js';

// M15: the hook fetches a short-lived stream ticket before opening the EventSource.
vi.mock('../lib/api.js', async (importOriginal) => ({
  ...(await importOriginal()),
  getStreamTicket: vi.fn(async () => ({ ticket: 'tkt', expires_in: 120 })),
}));

/** Let the ticket promise chain settle (microtasks only, so it also works with fake timers). */
async function flush() {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => { await Promise.resolve(); });
  }
}

const BID = 'b7a1c2d3-0000-4000-8000-000000000002';

const baseBatch = {
  id: BID, batch_id: BID, filename: 'live.csv', status: 'QUEUED', total_rows: 3, valid_rows: 2,
  invalid_rows: 1, queued_rows: 2, processing_rows: 0, completed_rows: 0, failed_rows: 0,
  duplicate_rows: 0, error_code: null, error_message: null,
  created_at: '2026-12-03T10:00:00+00:00', started_at: null, completed_at: null,
};
const baseRows = [
  { batch_row_id: 'r1', row_number: 1, line_number: 2, status: 'QUEUED', error_code: null,
    error_message: null, lead_id: null, lead_status: null, is_duplicate: false, source: 'email',
    raw_text_preview: 'Hi from Northstar' },
  { batch_row_id: 'r2', row_number: 2, line_number: 3, status: 'QUEUED', error_code: null,
    error_message: null, lead_id: null, lead_status: null, is_duplicate: false, source: 'dm',
    raw_text_preview: 'billing broken' },
  { batch_row_id: 'r3', row_number: 3, line_number: 4, status: 'INVALID',
    error_code: 'INVALID_SOURCE', error_message: 'source must be one of: email, form, dm, transcript.',
    lead_id: null, lead_status: null, is_duplicate: false, source: 'fax', raw_text_preview: 'bad' },
];
const snapshotData = (batch = {}, rows = baseRows) => ({ batch: { ...baseBatch, ...batch }, rows });
const progress = (p) => ({ queued: 0, processing: 0, completed: 0, failed: 0, invalid: 1,
  duplicate: 0, total: 3, ...p });

async function setup({ detail } = {}) {
  FakeEventSource.reset();
  vi.stubGlobal('EventSource', FakeEventSource);
  const api = mockApi({
    [`/api/batches/${BID}`]: () => json(detail ? detail() : { ...baseBatch, rows: baseRows }),
    '/api/batches': () => json({ items: [], page: 1, page_size: 10, total: 0, total_pages: 1 }),
  });
  render(<MemoryRouter initialEntries={[`/intake?tab=csv&batch=${BID}`]}><LeadIntakePage /></MemoryRouter>);
  await flush();
  return api;
}

const es = () => FakeEventSource.last();
const send = (type, id, data) => act(() => es().emit(type, id, data));
const pct = () => screen.getByTestId('progress-pct').textContent;
const panel = () => screen.getByRole('heading', { name: /^Batch / }).closest('section');
const row = (n) => within(within(panel()).getByRole('table')).getAllByRole('row')[n];
const conn = () => panel().querySelector('.conn');

afterEach(() => vi.unstubAllGlobals());

describe('Live batch progress (SSE)', () => {
  it('opens the stream without a cursor and renders the initial snapshot', async () => {
    await setup();
    expect(es().url).toMatch(new RegExp(`/api/batches/${BID}/events[?]ticket=tkt$`));
    act(() => es().open());
    send('batch.snapshot', 3, snapshotData());
    expect(await screen.findByText(BID)).toBeInTheDocument();
    expect(screen.getAllByText('live.csv').length).toBeGreaterThan(0);
    expect(pct()).toBe('0%');
    expect(screen.getByText(/waiting for the background worker/)).toBeInTheDocument();
    expect(conn()).toHaveAttribute('data-state', 'live');
    expect(within(row(3)).getByText('Invalid')).toBeInTheDocument();
    expect(within(row(3)).getByText('Validation')).toBeInTheDocument();
  });

  it('applies progress and row completion from events, with real counters only', async () => {
    await setup();
    act(() => es().open());
    send('batch.snapshot', 3, snapshotData());
    send('row.processing', 4, { batch_row_id: 'r1', row_number: 1, attempt: 1 });
    send('batch.progress', 5, progress({ queued: 1, processing: 1 }));
    expect(within(row(1)).getByText('Processing')).toBeInTheDocument();
    expect(screen.queryByText(/waiting for the background worker/)).not.toBeInTheDocument();
    expect(pct()).toBe('0%');
    send('row.completed', 6, { batch_row_id: 'r1', row_number: 1, lead_id: LEAD_ID, submission_id: 's',
      lead_status: 'AUTO_QUALIFIED', duplicate: false, routing_reason: 'ok' });
    send('batch.progress', 7, progress({ queued: 1, completed: 1 }));
    expect(pct()).toBe('50%');
    expect(within(row(1)).getByRole('link', { name: /^Lead / })).toHaveAttribute('href', `/leads/${LEAD_ID}`);
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '50');
  });

  it('shows a terminal row failure distinctly from an invalid row', async () => {
    await setup();
    act(() => es().open());
    send('batch.snapshot', 3, snapshotData());
    send('row.failed', 4, { batch_row_id: 'r2', row_number: 2, error_code: 'PROCESSING_ERROR',
      error_message: 'temporary', retryable: true, attempt: 1 });
    expect(within(row(2)).getByText('Will retry')).toBeInTheDocument();
    send('row.failed', 5, { batch_row_id: 'r2', row_number: 2, error_code: 'PROCESSING_FAILED',
      error_message: 'Processing failed; the lead was routed to manual review.', retryable: false, attempt: 3 });
    expect(within(row(2)).getByText('Failed')).toBeInTheDocument();
    expect(within(row(2)).getByText('PROCESSING_FAILED')).toBeInTheDocument();
    expect(within(row(2)).getByText('Processing')).toBeInTheDocument(); // error kind label
    expect(within(row(3)).getByText('Invalid').closest('.badge')).toHaveAttribute('data-tone', 'invalid');
    expect(within(row(2)).getByText('Failed').closest('.badge')).toHaveAttribute('data-tone', 'red');
  });

  it('ignores duplicate events', async () => {
    await setup();
    act(() => es().open());
    send('batch.snapshot', 3, snapshotData());
    send('batch.progress', 4, progress({ queued: 1, completed: 1 }));
    expect(pct()).toBe('50%');
    send('batch.progress', 4, progress({ completed: 2 })); // replayed duplicate id
    send('batch.progress', 2, progress({ completed: 2 })); // older id
    expect(pct()).toBe('50%');
  });

  it('reopens from the last applied id when a gap is detected', async () => {
    vi.useFakeTimers();
    try {
      await setup();
      act(() => es().open());
      send('batch.snapshot', 3, snapshotData());
      send('batch.progress', 6, progress({ completed: 2 })); // 4 and 5 missing
      expect(pct()).toBe('0%');
      expect(conn()).toHaveAttribute('data-state', 'reconnecting');
      const first = es();
      await act(async () => { vi.advanceTimersByTime(1100); });
      await flush();
      expect(first.closed).toBe(true);
      expect(es()).not.toBe(first);
      expect(es().url).toMatch(/\?last_event_id=3&ticket=tkt$/);
    } finally {
      vi.useRealTimers();
    }
  });

  it('survives a temporary disconnect and resumes on the browser reconnect', async () => {
    await setup();
    act(() => es().open());
    send('batch.snapshot', 3, snapshotData());
    act(() => es().drop());
    expect(conn()).toHaveAttribute('data-state', 'reconnecting');
    expect(screen.getByText(/Reconnecting and resuming from the last received event/)).toBeInTheDocument();
    // The browser reconnects itself (same EventSource, Last-Event-ID header) and replays.
    act(() => es().open());
    send('batch.progress', 4, progress({ queued: 1, completed: 1 }));
    expect(conn()).toHaveAttribute('data-state', 'live');
    expect(pct()).toBe('50%');
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it('reconnects with the cursor itself when the browser gives up', async () => {
    vi.useFakeTimers();
    try {
      await setup();
      act(() => es().open());
      send('batch.snapshot', 3, snapshotData());
      send('batch.progress', 4, progress({ queued: 1, processing: 1 }));
      act(() => es().fail()); // e.g. HTTP 503 while the API restarts
      expect(conn()).toHaveAttribute('data-state', 'reconnecting');
      await act(async () => { vi.advanceTimersByTime(1100); });
      await flush();
      expect(FakeEventSource.instances).toHaveLength(2);
      expect(es().url).toMatch(/\?last_event_id=4&ticket=tkt$/);
      act(() => es().open());
      send('batch.progress', 5, progress({ queued: 1, completed: 1 }));
      expect(pct()).toBe('50%');
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes the connection after batch.completed', async () => {
    await setup();
    act(() => es().open());
    send('batch.snapshot', 3, snapshotData());
    send('batch.progress', 4, progress({ completed: 2 }));
    send('batch.completed', 5, { total_rows: 3, valid_rows: 2, invalid_rows: 1, queued_rows: 0,
      processing_rows: 0, completed_rows: 2, failed_rows: 0, duplicate_rows: 0,
      completed_at: '2026-12-03T10:01:00+00:00' });
    expect(es().closed).toBe(true);
    expect(conn()).toHaveAttribute('data-state', 'closed');
    expect(pct()).toBe('100%');
    expect(within(panel()).getAllByText('Completed').length).toBeGreaterThan(0);
    // An error callback after closing must not resurrect the stream.
    act(() => es().onerror?.({}));
    expect(FakeEventSource.instances).toHaveLength(1);
  });

  it('closes immediately when the snapshot shows a finished batch', async () => {
    await setup();
    act(() => es().open());
    send('batch.snapshot', 9, snapshotData({ status: 'COMPLETED', queued_rows: 0, completed_rows: 2,
      completed_at: '2026-12-03T10:01:00+00:00' }));
    expect(es().closed).toBe(true);
    expect(pct()).toBe('100%');
  });

  it('manual refresh loads the REST state and re-syncs the stream from a snapshot', async () => {
    let completed = false;
    const { calls } = await setup({
      detail: () => (completed
        ? { ...baseBatch, status: 'COMPLETED', queued_rows: 0, completed_rows: 2,
          completed_at: '2026-12-03T10:01:00+00:00', rows: baseRows }
        : { ...baseBatch, status: 'PROCESSING', queued_rows: 1, completed_rows: 1, rows: baseRows }),
    });
    act(() => es().open());
    send('batch.snapshot', 3, snapshotData());
    const first = es();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh status' }));
    await waitFor(() => expect(pct()).toBe('50%'));
    await flush();
    expect(first.closed).toBe(true);
    expect(es()).not.toBe(first);
    expect(es().url).toMatch(/\/events\?ticket=tkt$/); // no cursor: the server sends a fresh snapshot
    completed = true;
    fireEvent.click(screen.getByRole('button', { name: 'Refresh status' }));
    await waitFor(() => expect(pct()).toBe('100%'));
    expect(es().closed).toBe(true);
    expect(conn()).toHaveAttribute('data-state', 'closed');
    expect(calls.filter((c) => c.url.pathname === `/api/batches/${BID}`)).toHaveLength(2);
  });
});
