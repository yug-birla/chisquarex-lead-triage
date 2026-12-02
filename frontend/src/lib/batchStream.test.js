import { batchStreamReducer, eventsUrl, initialStreamState, rowList } from './batchStream.js';

const BID = 'b7a1c2d3-0000-4000-8000-000000000001';

function snapshot(seq = 3) {
  return {
    type: 'snapshot', seq,
    data: {
      batch: { id: BID, batch_id: BID, filename: 'x.csv', status: 'QUEUED', total_rows: 3,
        valid_rows: 2, invalid_rows: 1, queued_rows: 2, processing_rows: 0, completed_rows: 0,
        failed_rows: 0, duplicate_rows: 0, created_at: '2026-12-03T10:00:00+00:00', event_seq: seq },
      rows: [
        { row_number: 1, status: 'QUEUED', error_code: null, lead_id: null },
        { row_number: 2, status: 'QUEUED', error_code: null, lead_id: null },
        { row_number: 3, status: 'INVALID', error_code: 'INVALID_SOURCE', lead_id: null },
      ],
    },
  };
}
const ev = (seq, eventType, data) => ({ type: 'event', seq, eventType, data });
const progress = (p) => ({ queued: 0, processing: 0, completed: 0, failed: 0, invalid: 1, duplicate: 0, total: 3, ...p });

describe('batchStreamReducer', () => {
  it('applies the initial snapshot', () => {
    const s = batchStreamReducer(initialStreamState, snapshot());
    expect(s.lastSeq).toBe(3);
    expect(s.batch.status).toBe('QUEUED');
    expect(rowList(s).map((r) => r.status)).toEqual(['QUEUED', 'QUEUED', 'INVALID']);
  });

  it('ignores events before the first snapshot', () => {
    expect(batchStreamReducer(initialStreamState, ev(1, 'batch.progress', progress({})))).toBe(initialStreamState);
  });

  it('applies progress, completion and failure in order', () => {
    let s = batchStreamReducer(initialStreamState, snapshot());
    s = batchStreamReducer(s, ev(4, 'row.processing', { batch_row_id: 'a', row_number: 1, attempt: 1 }));
    expect(s.rows[1].status).toBe('PROCESSING');
    s = batchStreamReducer(s, ev(5, 'batch.progress', progress({ queued: 1, processing: 1 })));
    expect(s.batch.status).toBe('PROCESSING');
    expect(s.batch.processing_rows).toBe(1);
    s = batchStreamReducer(s, ev(6, 'row.completed', { batch_row_id: 'a', row_number: 1, lead_id: 'L1',
      submission_id: 'S1', lead_status: 'AUTO_QUALIFIED', duplicate: true, routing_reason: 'ok' }));
    expect(s.rows[1]).toMatchObject({ status: 'COMPLETED', lead_id: 'L1', is_duplicate: true });
    s = batchStreamReducer(s, ev(7, 'row.failed', { batch_row_id: 'b', row_number: 2, error_code: 'PROCESSING_ERROR',
      error_message: 'x', retryable: true, attempt: 1 }));
    expect(s.rows[2].status).toBe('QUEUED'); // retry pending
    s = batchStreamReducer(s, ev(8, 'row.failed', { batch_row_id: 'b', row_number: 2, error_code: 'PROCESSING_FAILED',
      error_message: 'y', retryable: false, attempt: 3 }));
    expect(s.rows[2]).toMatchObject({ status: 'FAILED', error_code: 'PROCESSING_FAILED' });
    s = batchStreamReducer(s, ev(9, 'batch.progress', progress({ completed: 1, failed: 1, duplicate: 1 })));
    s = batchStreamReducer(s, ev(10, 'batch.completed', { total_rows: 3, valid_rows: 2, invalid_rows: 1,
      queued_rows: 0, processing_rows: 0, completed_rows: 1, failed_rows: 1, duplicate_rows: 1,
      completed_at: '2026-12-03T10:01:00+00:00' }));
    expect(s.batch).toMatchObject({ status: 'COMPLETED', completed_rows: 1, failed_rows: 1,
      completed_at: '2026-12-03T10:01:00+00:00' });
    expect(s.lastSeq).toBe(10);
  });

  it('keeps upload-time validation failures distinct from processing failures', () => {
    let s = batchStreamReducer(initialStreamState, snapshot(0));
    s = batchStreamReducer(s, ev(1, 'row.failed', { batch_row_id: 'c', row_number: 3,
      error_code: 'INVALID_SOURCE', error_message: 'bad', retryable: false, attempt: 0 }));
    expect(s.rows[3].status).toBe('INVALID');
  });

  it('ignores duplicate events (same or older id)', () => {
    let s = batchStreamReducer(initialStreamState, snapshot());
    s = batchStreamReducer(s, ev(4, 'batch.progress', progress({ queued: 1, processing: 1 })));
    const again = batchStreamReducer(s, ev(4, 'batch.progress', progress({ queued: 0, completed: 2 })));
    expect(again).toBe(s);
    expect(batchStreamReducer(s, ev(2, 'batch.progress', progress({})))).toBe(s);
  });

  it('flags a gap for resync instead of applying out-of-order events', () => {
    const s = batchStreamReducer(initialStreamState, snapshot());
    const gap = batchStreamReducer(s, ev(6, 'batch.progress', progress({ completed: 2 })));
    expect(gap.needsResync).toBe(true);
    expect(gap.lastSeq).toBe(3);
    expect(gap.batch.completed_rows).toBe(0);
  });

  it('a newer snapshot replaces the state; a REST detail resets the cursor', () => {
    let s = batchStreamReducer(initialStreamState, snapshot(3));
    s = batchStreamReducer(s, { type: 'detail', data: { ...snapshot().data.batch, status: 'COMPLETED', rows: [] } });
    expect(s.lastSeq).toBeNull();
    expect(s.batch.status).toBe('COMPLETED');
  });

  it('marks a batch.error as FAILED', () => {
    let s = batchStreamReducer(initialStreamState, snapshot(0));
    s = batchStreamReducer(s, ev(1, 'batch.error', { code: 'CSV_EMPTY', message: 'empty' }));
    expect(s.batch).toMatchObject({ status: 'FAILED', error_code: 'CSV_EMPTY' });
  });
});

describe('eventsUrl', () => {
  it('adds the cursor only when known', () => {
    expect(eventsUrl(BID, null)).toMatch(new RegExp(`/api/batches/${BID}/events$`));
    expect(eventsUrl(BID, 0)).toMatch(/\?last_event_id=0$/);
    expect(eventsUrl(BID, 42)).toMatch(/\?last_event_id=42$/);
  });
});
