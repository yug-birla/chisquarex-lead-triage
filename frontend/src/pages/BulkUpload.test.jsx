import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import LeadIntakePage from './LeadIntakePage.jsx';
import { formatBytes, precheckFile } from './BulkUpload.jsx';
import { LEAD_ID, json, mockApi } from '../test/mockApi.js';

const BATCH_ID = 'b7a1c2d3-0000-4000-8000-000000000001';

function batchDetail(overrides = {}) {
  return {
    batch_id: BATCH_ID, filename: 'leads.csv', status: 'PROCESSING', total_rows: 4,
    valid_rows: 3, invalid_rows: 1, queued_rows: 1, processing_rows: 0, completed_rows: 2,
    failed_rows: 0, duplicate_rows: 1, error_code: null, error_message: null,
    created_at: '2026-12-03T10:00:00+00:00', started_at: '2026-12-03T10:00:02+00:00',
    completed_at: null, events_url: `/api/batches/${BATCH_ID}/events`,
    detail_url: `/api/batches/${BATCH_ID}`,
    rows: [
      { batch_row_id: 'r1', row_number: 1, line_number: 2, status: 'COMPLETED', error_code: null,
        error_message: null, lead_id: LEAD_ID, lead_status: 'AUTO_QUALIFIED',
        processing_status: 'COMPLETED', is_duplicate: false, source: 'email', external_id: 'X-1',
        raw_text_preview: 'Hi from Northstar' },
      { batch_row_id: 'r2', row_number: 2, line_number: 3, status: 'COMPLETED', error_code: null,
        error_message: null, lead_id: LEAD_ID, lead_status: 'AUTO_QUALIFIED',
        processing_status: 'COMPLETED', is_duplicate: true, source: 'form', external_id: null,
        raw_text_preview: 'Hi from Northstar' },
      { batch_row_id: 'r3', row_number: 3, line_number: 4, status: 'INVALID',
        error_code: 'INVALID_SOURCE', error_message: 'source must be one of: email, form, dm, transcript.',
        lead_id: null, lead_status: null, processing_status: null, is_duplicate: false,
        source: 'fax', external_id: null, raw_text_preview: 'bad' },
      { batch_row_id: 'r4', row_number: 4, line_number: 5, status: 'QUEUED', error_code: null,
        error_message: null, lead_id: null, lead_status: null, processing_status: null,
        is_duplicate: false, source: 'dm', external_id: null, raw_text_preview: 'billing broken' },
    ],
    ...overrides,
  };
}

const list = (items = []) => json({ items, page: 1, page_size: 10, total: items.length, total_pages: 1 });

const renderPage = (path = '/intake?tab=csv') =>
  render(<MemoryRouter initialEntries={[path]}><LeadIntakePage /></MemoryRouter>);

const csvFile = (content = 'source,raw_text\nemail,hi\n', name = 'leads.csv') =>
  new File([content], name, { type: 'text/csv' });

function selectFile(file) {
  const input = document.querySelector('input[type="file"]');
  fireEvent.change(input, { target: { files: [file] } });
}

afterEach(() => vi.unstubAllGlobals());

describe('Bulk CSV upload', () => {
  it('shows the tab, format help and a sample download', async () => {
    mockApi({ '/api/batches': () => list() });
    renderPage();
    expect(screen.getByRole('tab', { name: 'Bulk CSV upload' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Drag and drop a CSV file here')).toBeInTheDocument();
    const sample = screen.getByRole('link', { name: 'Download sample CSV' });
    expect(sample).toHaveAttribute('href', '/sample-leads.csv');
    expect(sample).toHaveAttribute('download');
    for (const col of ['source', 'raw_text', 'external_id']) {
      expect(screen.getByText(col, { selector: 'code' })).toBeInTheDocument();
    }
    expect(await screen.findByText('No batches yet')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload & process' })).toBeDisabled();
  });

  it('shows the selected file name and size, and pre-checks the type', () => {
    mockApi({ '/api/batches': () => list() });
    renderPage();
    selectFile(csvFile());
    expect(screen.getByText('leads.csv')).toBeInTheDocument();
    expect(screen.getByText('25 B')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Upload & process' })).toBeEnabled();

    selectFile(new File(['x'], 'leads.xlsx', { type: 'application/vnd.ms-excel' }));
    expect(screen.getByRole('alert')).toHaveTextContent('must be a .csv file');
    expect(screen.getByRole('button', { name: 'Upload & process' })).toBeDisabled();
  });

  it('accepts a dropped file', () => {
    mockApi({ '/api/batches': () => list() });
    renderPage();
    const zone = screen.getByText('Drag and drop a CSV file here').closest('label');
    fireEvent.dragOver(zone, { dataTransfer: { files: [] } });
    expect(zone).toHaveAttribute('data-active', 'true');
    fireEvent.drop(zone, { dataTransfer: { files: [csvFile('a', 'dropped.csv')] } });
    expect(screen.getByText('dropped.csv')).toBeInTheDocument();
  });

  it('uploads as multipart and shows the batch with real row statuses', async () => {
    const { calls } = mockApi({
      'POST /api/batches': () => json({
        batch_id: BATCH_ID, status: 'QUEUED', total_rows: 4, valid_rows: 3, invalid_rows: 1,
        invalid_row_errors: [{ row_number: 3, error_code: 'INVALID_SOURCE', error_message: 'bad' }],
        events_url: `/api/batches/${BATCH_ID}/events`, detail_url: `/api/batches/${BATCH_ID}`,
      }, 202),
      [`/api/batches/${BATCH_ID}`]: () => json(batchDetail()),
      '/api/batches': () => list([batchDetail()]),
    });
    renderPage();
    selectFile(csvFile());
    fireEvent.click(screen.getByRole('button', { name: 'Upload & process' }));

    expect(await screen.findByText(/Accepted 3 of 4 rows; 1 invalid/)).toBeInTheDocument();
    const post = calls.find((c) => c.init.method === 'POST');
    expect(post.init.body).toBeInstanceOf(FormData);
    expect(post.init.body.get('file').name).toBe('leads.csv');

    const panel = (await screen.findByRole('heading', { name: /^Batch / })).closest('section');
    // The batch detail (and its row table) loads after the heading renders, so wait for it.
    const table = await within(panel).findByRole('table', {}, { timeout: 5000 });
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows).toHaveLength(4);
    expect(within(rows[0]).getByRole('link', { name: /^Lead / })).toHaveAttribute('href', `/leads/${LEAD_ID}`);
    expect(within(rows[0]).getByText('Auto-qualified')).toBeInTheDocument();
    expect(within(rows[1]).getByText('Duplicate')).toBeInTheDocument();
    expect(within(rows[2]).getByText('Invalid')).toBeInTheDocument();
    expect(within(rows[2]).getByText('INVALID_SOURCE')).toBeInTheDocument();
    expect(within(rows[3]).getByText('Waiting for the worker')).toBeInTheDocument();
    expect(within(panel).getByText('2 of 3 valid rows processed', { exact: false })).toBeInTheDocument();
    // Counters come straight from the API.
    expect(within(panel).getByRole('img').getAttribute('aria-label')).toBe(
      'Completed: 2, Processing: 0, Pending: 1, Failed: 0, Invalid: 1',
    );
  });

  it('refreshes the batch on request instead of polling', async () => {
    let n = 0;
    const { calls } = mockApi({
      [`/api/batches/${BATCH_ID}`]: () => {
        n += 1;
        return json(batchDetail(n > 1 ? { status: 'COMPLETED', queued_rows: 0, completed_rows: 3,
          completed_at: '2026-12-03T10:01:00+00:00' } : {}));
      },
      '/api/batches': () => list(),
    });
    renderPage(`/intake?tab=csv&batch=${BATCH_ID}`);
    expect(await screen.findByText(/2 of 3 valid rows processed/)).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 50));
    expect(calls.filter((c) => c.url.pathname.endsWith(BATCH_ID))).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh status' }));
    await waitFor(() => expect(screen.getAllByText('Completed').length).toBeGreaterThan(1));
    expect(screen.getByTestId('progress-pct')).toHaveTextContent('100%');
  });

  it('explains a rejected file and queues nothing', async () => {
    mockApi({
      'POST /api/batches': () => json({ error: {
        code: 'CSV_MISSING_HEADERS', message: 'Missing required column(s): raw_text.',
        details: { missing: ['raw_text'], found: ['source', 'text'], batch_id: 'x' },
        request_id: 'req_9' } }, 400),
      '/api/batches': () => list(),
    });
    renderPage();
    selectFile(csvFile('source,text\nemail,a\n'));
    fireEvent.click(screen.getByRole('button', { name: 'Upload & process' }));
    const alert = await screen.findByText(/The file was not accepted/);
    const box = alert.closest('[role="alert"]');
    expect(box).toHaveTextContent('CSV_MISSING_HEADERS');
    expect(box).toHaveTextContent('Missing: raw_text');
    expect(box).toHaveTextContent('No rows were queued.');
    expect(box).toHaveTextContent('req_9');
  });

  it('shows a rejected batch from the recent list', async () => {
    mockApi({
      [`/api/batches/${BATCH_ID}`]: () => json(batchDetail({ status: 'FAILED', error_code: 'CSV_EMPTY',
        error_message: 'The file is empty.', total_rows: 0, valid_rows: 0, invalid_rows: 0, rows: [] })),
      '/api/batches': () => list([batchDetail({ status: 'FAILED', filename: 'empty.csv' })]),
    });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'empty.csv' }));
    expect(await screen.findByText('The file was rejected (CSV_EMPTY)')).toBeInTheDocument();
  });
});

describe('upload helpers', () => {
  it('formats sizes and pre-checks files', () => {
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(2048)).toBe('2.0 KB');
    expect(precheckFile(null)).toMatch(/Choose/);
    expect(precheckFile(new File([''], 'a.csv'))).toMatch(/empty/);
    expect(precheckFile({ name: 'big.csv', size: 1024 * 1024 + 1, type: 'text/csv' })).toMatch(/limit is 1 MiB/);
    expect(precheckFile(csvFile())).toBeNull();
  });
});
