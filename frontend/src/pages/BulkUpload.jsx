import { useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import Panel from '../components/Panel.jsx';
import PipelineStrip from '../components/PipelineStrip.jsx';
import StatCard from '../components/StatCard.jsx';
import StatusBadge from '../components/StatusBadge.jsx';
import { EmptyState, ErrorState, LoadingState } from '../components/States.jsx';
import { getBatch, listBatches, uploadBatch } from '../lib/api.js';
import { SOURCE_LABELS, formatDateTime, formatRelative, shortId } from '../lib/format.js';
import { useApi } from '../lib/useApi.js';

// Mirrors the server limits (plan §5.2); the server re-validates everything.
export const MAX_CSV_BYTES = 1024 * 1024;
export const MAX_CSV_ROWS = 200;
export const SAMPLE_CSV_URL = '/sample-leads.csv';

export const BATCH_META = {
  QUEUED: { label: 'Queued', tone: 'grey' },
  PROCESSING: { label: 'Processing', tone: 'amber' },
  COMPLETED: { label: 'Completed', tone: 'lime' },
  FAILED: { label: 'Rejected', tone: 'red' },
};

export const ROW_META = {
  INVALID: { label: 'Invalid', tone: 'red' },
  QUEUED: { label: 'Queued', tone: 'grey' },
  PROCESSING: { label: 'Processing', tone: 'amber' },
  COMPLETED: { label: 'Completed', tone: 'lime' },
  FAILED: { label: 'Failed', tone: 'red' },
};

const ERROR_HELP = {
  CSV_MISSING_HEADERS: 'Add the missing column headers to the first row and upload again.',
  CSV_DUPLICATE_HEADERS: 'Each column header may appear only once (headers are case-insensitive).',
  CSV_EMPTY: 'The file needs a header row and at least one data row.',
  CSV_TOO_MANY_ROWS: `Split the file into batches of at most ${MAX_CSV_ROWS} rows.`,
  CSV_ENCODING_UNSUPPORTED: 'Save the file as "CSV UTF-8" and upload again.',
  INVALID_CSV_FILE: 'Upload a plain-text CSV file.',
  PAYLOAD_TOO_LARGE: 'The file must be 1 MiB or smaller.',
  RATE_LIMITED: 'Too many uploads in a short time. Wait a few minutes and try again.',
};

export const ROW_ERROR_TEXT = {
  MALFORMED_ROW: 'Wrong number of columns or broken quoting',
  INVALID_SOURCE: 'source must be email, form, dm or transcript',
  INVALID_RAW_TEXT: 'raw_text is empty',
  RAW_TEXT_TOO_LONG: 'raw_text is longer than 10,000 characters',
  INVALID_EXTERNAL_ID: 'external_id is too long or has control characters',
  PROCESSING_ERROR: 'Processing failed; it will be retried',
  PROCESSING_FAILED: 'Processing failed after all retries',
  LEASE_EXPIRED: 'The worker stopped responding after the last retry',
};

export function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

/** Client-side pre-check for obvious mistakes; returns an error message or null. */
export function precheckFile(file) {
  if (!file) return 'Choose a CSV file first.';
  if (!/\.csv$/i.test(file.name) && file.type !== 'text/csv') return 'The file must be a .csv file.';
  if (file.size === 0) return 'The file is empty.';
  if (file.size > MAX_CSV_BYTES) {
    return `The file is ${formatBytes(file.size)}; the limit is 1 MiB.`;
  }
  return null;
}

function Badge({ meta, value }) {
  const m = meta[value] || { label: value, tone: 'grey' };
  return <span className="badge" data-tone={m.tone}>{m.label}</span>;
}

export default function BulkUpload() {
  const [searchParams, setSearchParams] = useSearchParams();
  const batchId = searchParams.get('batch');
  const [recentKey, setRecentKey] = useState(0);

  function openBatch(id) {
    setSearchParams(id ? { tab: 'csv', batch: id } : { tab: 'csv' });
  }

  return (
    <>
      <div className="intake">
        <UploadPanel onUploaded={(id) => { openBatch(id); setRecentKey((k) => k + 1); }} />
        <FormatPanel />
      </div>
      {batchId && <BatchDetail key={batchId} batchId={batchId} onClose={() => openBatch(null)} />}
      <RecentBatches key={recentKey} activeId={batchId} onOpen={openBatch} />
    </>
  );
}

// ---------------------------------------------------------------- upload

function UploadPanel({ onUploaded }) {
  const [file, setFile] = useState(null);
  const [dragging, setDragging] = useState(false);
  const [clientError, setClientError] = useState(null);
  const [state, setState] = useState({ status: 'idle', error: null, result: null });
  const inputRef = useRef(null);
  const busy = state.status === 'loading';

  function choose(next) {
    setFile(next || null);
    setClientError(next ? precheckFile(next) : null);
    setState({ status: 'idle', error: null, result: null });
  }

  function onDrop(event) {
    event.preventDefault();
    setDragging(false);
    if (busy) return;
    const dropped = event.dataTransfer?.files?.[0];
    if (dropped) choose(dropped);
  }

  async function submit(event) {
    event.preventDefault();
    const problem = precheckFile(file);
    if (problem) {
      setClientError(problem);
      return;
    }
    setState({ status: 'loading', error: null, result: null });
    try {
      const result = await uploadBatch(file);
      setState({ status: 'done', error: null, result });
      setFile(null);
      if (inputRef.current) inputRef.current.value = '';
      onUploaded(result.batch_id);
    } catch (error) {
      setState({ status: 'error', error, result: null });
    }
  }

  const err = state.error;
  return (
    <Panel title="Upload CSV" as="section">
      <form className="intake-form" onSubmit={submit} noValidate>
        <label
          className="dropzone"
          data-active={dragging}
          data-has-file={Boolean(file)}
          onDragOver={(e) => { e.preventDefault(); if (!busy) setDragging(true); }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
        >
          <input ref={inputRef} type="file" accept=".csv,text/csv" className="visually-hidden"
            aria-describedby="csv-help" disabled={busy}
            onChange={(e) => choose(e.target.files?.[0])} />
          <span className="dropzone-icon" aria-hidden="true">CSV</span>
          <span className="dropzone-title">
            {dragging ? 'Drop the file to select it' : 'Drag and drop a CSV file here'}
          </span>
          <span className="dropzone-hint">
            or <span className="dropzone-link">choose a file</span> · UTF-8, up to 1 MiB and {MAX_CSV_ROWS} rows
          </span>
        </label>

        {file && (
          <div className="file-chip">
            <span className="file-name" title={file.name}>{file.name}</span>
            <span className="cell-muted num">{formatBytes(file.size)}</span>
            <button type="button" className="btn btn-sm btn-ghost" disabled={busy}
              onClick={() => { choose(null); if (inputRef.current) inputRef.current.value = ''; }}>
              Remove
            </button>
          </div>
        )}
        <span id="csv-help" className={clientError ? 'field-error' : 'field-hint'} role={clientError ? 'alert' : undefined}>
          {clientError || 'Rows are processed in the background. Invalid rows are reported and skipped; the rest continue.'}
        </span>

        <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <button type="submit" className="btn btn-primary" disabled={busy || !file || Boolean(clientError)}>
            {busy ? 'Uploading…' : 'Upload & process'}
          </button>
          <a className="btn" href={SAMPLE_CSV_URL} download="sample-leads.csv">Download sample CSV</a>
          {busy && (
            <span className="working" role="status">
              <span className="spinner" aria-hidden="true" />
              Validating the file…
            </span>
          )}
        </div>
      </form>

      {state.status === 'error' && (
        <div className="state" data-tone="error" role="alert" style={{ marginTop: 16 }}>
          <p className="state-title">The file was not accepted{err.code && err.status ? ` (${err.code})` : ''}</p>
          <p>{err.message}</p>
          {ERROR_HELP[err.code] && <p>{ERROR_HELP[err.code]}</p>}
          {err.details?.missing && (
            <p>Missing: <code>{err.details.missing.join(', ')}</code>
              {err.details.found?.length > 0 && <> · found: <code>{err.details.found.join(', ')}</code></>}
            </p>
          )}
          <p className="cell-muted">No rows were queued.{err.requestId && ` Request ID: ${err.requestId}`}</p>
        </div>
      )}
      {state.status === 'done' && (
        <p className="field-hint" role="status" style={{ marginTop: 16 }}>
          Accepted {state.result.valid_rows} of {state.result.total_rows} rows
          {state.result.invalid_rows > 0 && `; ${state.result.invalid_rows} invalid`}. Batch details are shown below.
        </p>
      )}
    </Panel>
  );
}

function FormatPanel() {
  return (
    <Panel title="CSV format" note="First row must be the header. Column order does not matter.">
      <dl className="columns-list">
        {[
          ['source', true, 'email, form, dm or transcript'],
          ['raw_text', true, 'The message, up to 10,000 characters. Quote values that contain commas or line breaks.'],
          ['external_id', false, 'Your own ID, up to 128 characters'],
        ].map(([name, required, rule]) => (
          <div key={name}>
            <dt>
              <code>{name}</code>
              <span className="badge" data-tone={required ? 'lime' : 'grey'}>{required ? 'Required' : 'Optional'}</span>
            </dt>
            <dd>{rule}</dd>
          </div>
        ))}
      </dl>
      <ul className="format-rules">
        <li>Headers are case-insensitive; other columns are ignored.</li>
        <li>Blank lines are skipped. Repeated messages link to the existing lead.</li>
        <li>Missing headers, an empty file or more than {MAX_CSV_ROWS} rows rejects the whole file.</li>
      </ul>
    </Panel>
  );
}

// ---------------------------------------------------------------- batch detail

function BatchDetail({ batchId, onClose }) {
  const { data, error, loading, reload } = useApi((signal) => getBatch(batchId, { signal }), [batchId]);

  if (!data) {
    return (
      <Panel title="Batch" className="batch-panel">
        {error ? <ErrorState error={error} onRetry={reload} title="This batch could not be loaded" />
          : <LoadingState label="Loading batch" />}
      </Panel>
    );
  }

  const active = data.status === 'QUEUED' || data.status === 'PROCESSING';
  const done = data.completed_rows + data.failed_rows;
  const actions = (
    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
      <button type="button" className="btn btn-sm" onClick={reload} disabled={loading}>
        {loading ? 'Refreshing…' : 'Refresh status'}
      </button>
      <button type="button" className="btn btn-sm btn-ghost" onClick={onClose}>Close</button>
    </div>
  );
  return (
    <Panel title={`Batch ${shortId(data.batch_id)}`} note={data.filename || 'Untitled file'}
      actions={actions} className="batch-panel">
      <div className="batch-head">
        <Badge meta={BATCH_META} value={data.status} />
        <span className="cell-muted">
          Uploaded {formatDateTime(data.created_at)}
          {data.completed_at && ` · finished ${formatRelative(data.completed_at)}`}
        </span>
      </div>
      {error && <p className="field-error" role="alert">Refresh failed: {error.message}</p>}

      {data.status === 'FAILED' ? (
        <div className="state" data-tone="error">
          <p className="state-title">The file was rejected ({data.error_code})</p>
          <p>{data.error_message}</p>
          <p className="cell-muted">No rows were created and nothing was processed.</p>
        </div>
      ) : (
        <>
          <div className="stats batch-stats">
            <StatCard label="Rows" value={data.total_rows} meta={`${data.valid_rows} valid`} />
            <StatCard label="Completed" value={data.completed_rows} tone="lime"
              meta={`${data.duplicate_rows} duplicate${data.duplicate_rows === 1 ? '' : 's'}`} />
            <StatCard label="In queue" value={data.queued_rows + data.processing_rows} tone="amber"
              meta={`${data.processing_rows} processing now`} />
            <StatCard label="Failed" value={data.failed_rows} tone="red" />
            <StatCard label="Invalid" value={data.invalid_rows} tone="red" meta="Skipped, not processed" />
          </div>
          <div style={{ margin: '16px 0' }}>
            <PipelineStrip total={data.total_rows} segments={[
              { label: 'Completed', value: data.completed_rows, color: 'var(--lime)' },
              { label: 'Processing', value: data.processing_rows, color: 'var(--amber)' },
              { label: 'Queued', value: data.queued_rows, color: 'var(--rule-strong)' },
              { label: 'Failed', value: data.failed_rows, color: 'var(--red)' },
              { label: 'Invalid', value: data.invalid_rows, color: 'rgba(240, 100, 100, 0.45)' },
            ]} />
          </div>
          {active && (
            <p className="field-hint" role="status">
              {done} of {data.valid_rows} valid rows finished. Rows are processed by the background
              worker; select Refresh status to load the latest state.
            </p>
          )}
          <BatchRows rows={data.rows} />
        </>
      )}
    </Panel>
  );
}

function BatchRows({ rows }) {
  if (rows.length === 0) return null;
  return (
    <div className="table-wrap batch-rows">
      <table className="table">
        <thead>
          <tr>
            <th scope="col">Row</th>
            <th scope="col">Message</th>
            <th scope="col">Row status</th>
            <th scope="col">Result</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.batch_row_id}>
              <td className="num">
                {r.row_number}
                <span className="cell-muted row-line">line {r.line_number}</span>
              </td>
              <td className="row-message">
                <span className="cell-muted">
                  {SOURCE_LABELS[r.source] || r.source || '—'}
                  {r.external_id && ` · ${r.external_id}`}
                </span>
                <span className="cell-clip" title={r.raw_text_preview || ''}>{r.raw_text_preview || '—'}</span>
              </td>
              <td><Badge meta={ROW_META} value={r.status} /></td>
              <td className="row-result">
                {r.lead_id ? (
                  <span className="row-lead">
                    <Link to={`/leads/${r.lead_id}`}>Lead {shortId(r.lead_id)}</Link>
                    {r.lead_status ? <StatusBadge value={r.lead_status} />
                      : <StatusBadge kind="processing" value={r.processing_status} />}
                    {r.is_duplicate && <span className="badge">Duplicate</span>}
                  </span>
                ) : null}
                {r.error_code && (
                  <span className={r.status === 'QUEUED' ? 'row-error row-error-soft' : 'row-error'}>
                    <strong>{r.error_code}</strong> {r.error_message || ROW_ERROR_TEXT[r.error_code] || ''}
                  </span>
                )}
                {!r.lead_id && !r.error_code && <span className="cell-muted">Waiting for the worker</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ---------------------------------------------------------------- recent batches

function RecentBatches({ activeId, onOpen }) {
  const { data, error, loading, reload } = useApi((signal) => listBatches({ page_size: 10 }, { signal }), []);
  return (
    <Panel title="Recent batches" className="batch-panel"
      actions={<button type="button" className="btn btn-sm" onClick={reload} disabled={loading}>Refresh</button>}>
      {error && !data && <ErrorState error={error} onRetry={reload} />}
      {!data && !error && <LoadingState label="Loading batches" />}
      {data && data.items.length === 0 && (
        <EmptyState title="No batches yet">Upload a CSV file to process many leads at once.</EmptyState>
      )}
      {data && data.items.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th scope="col">File</th>
                <th scope="col">Status</th>
                <th scope="col" className="num">Rows</th>
                <th scope="col" className="hide-sm">Uploaded</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((b) => (
                <tr key={b.batch_id} data-active={b.batch_id === activeId || undefined}>
                  <td>
                    <button type="button" className="link-button cell-clip" onClick={() => onOpen(b.batch_id)}>
                      {b.filename || `Batch ${shortId(b.batch_id)}`}
                    </button>
                  </td>
                  <td><Badge meta={BATCH_META} value={b.status} /></td>
                  <td className="num">
                    {b.status === 'FAILED' ? '—' : `${b.completed_rows + b.failed_rows}/${b.valid_rows}`}
                    {b.invalid_rows > 0 && <span className="cell-muted"> +{b.invalid_rows} invalid</span>}
                  </td>
                  <td className="hide-sm cell-muted">{formatRelative(b.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  );
}
