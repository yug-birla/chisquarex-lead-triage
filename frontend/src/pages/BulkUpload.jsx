import { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AppLink } from '../lib/mode.jsx';
import Panel from '../components/Panel.jsx';
import PipelineStrip from '../components/PipelineStrip.jsx';
import StatCard from '../components/StatCard.jsx';
import StatusBadge from '../components/StatusBadge.jsx';
import { EmptyState, ErrorState, LoadingState } from '../components/States.jsx';
import { getBatch, listBatches, uploadBatch } from '../lib/api.js';
import { SOURCE_LABELS, formatDateTime, formatRelative, shortId } from '../lib/format.js';
import { useApi } from '../lib/useApi.js';
import { TERMINAL_STATUSES, rowList, useBatchStream } from '../lib/batchStream.js';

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
  INVALID: { label: 'Invalid', tone: 'invalid' },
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
      {batchId && (
        <BatchDetail key={batchId} batchId={batchId} onClose={() => openBatch(null)}
          onFinished={() => setRecentKey((k) => k + 1)} />
      )}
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

export const CONNECTION_META = {
  connecting: { label: 'Connecting', tone: 'grey' },
  live: { label: 'Live', tone: 'lime' },
  reconnecting: { label: 'Reconnecting', tone: 'amber' },
  closed: { label: 'Stream closed', tone: 'grey' },
  unsupported: { label: 'Manual refresh', tone: 'grey' },
};

/** Processed share of the valid rows, from server counters only. */
export function batchProgress(b) {
  const processed = b.completed_rows + b.failed_rows;
  if (b.valid_rows === 0) return { processed, pct: b.status === 'COMPLETED' ? 100 : 0 };
  return { processed, pct: Math.floor((processed / b.valid_rows) * 100) };
}

function BatchDetail({ batchId, onClose, onFinished }) {
  const { state, connection, attempts, applyDetail } = useBatchStream(batchId);
  const [refresh, setRefresh] = useState({ loading: false, error: null });
  const batch = state.batch;
  const rows = rowList(state);
  const finishedRef = useRef(false);

  const reload = useCallback(async () => {
    setRefresh({ loading: true, error: null });
    try {
      applyDetail(await getBatch(batchId));
      setRefresh({ loading: false, error: null });
    } catch (error) {
      setRefresh({ loading: false, error });
    }
  }, [batchId, applyDetail]);

  // Without EventSource support the page still works from the REST API.
  useEffect(() => {
    if (connection === 'unsupported' && !batch && !refresh.loading && !refresh.error) reload();
  }, [connection, batch, refresh.loading, refresh.error, reload]);

  useEffect(() => {
    if (batch && TERMINAL_STATUSES.has(batch.status) && !finishedRef.current) {
      finishedRef.current = true;
      onFinished?.();
    }
  }, [batch, onFinished]);

  const actions = (
    <div className="batch-actions">
      <span className="conn" data-state={connection} role="status" aria-live="polite">
        <span className="conn-dot" aria-hidden="true" />
        {CONNECTION_META[connection].label}
        {connection === 'reconnecting' && attempts > 0 && <span className="cell-muted"> · try {attempts}</span>}
      </span>
      <button type="button" className="btn btn-sm" onClick={reload} disabled={refresh.loading}>
        {refresh.loading ? 'Refreshing…' : 'Refresh status'}
      </button>
      <button type="button" className="btn btn-sm btn-ghost" onClick={onClose}>Close</button>
    </div>
  );

  if (!batch) {
    return (
      <Panel title={`Batch ${shortId(batchId)}`} actions={actions} className="batch-panel">
        {refresh.error ? <ErrorState error={refresh.error} onRetry={reload} title="This batch could not be loaded" />
          : <LoadingState label="Loading batch" />}
      </Panel>
    );
  }

  const active = batch.status === 'QUEUED' || batch.status === 'PROCESSING';
  const { processed, pct } = batchProgress(batch);
  const waitingForWorker = batch.status === 'QUEUED' && batch.processing_rows === 0;
  return (
    <Panel title={`Batch ${shortId(batch.batch_id)}`} note={batch.filename || 'Untitled file'}
      actions={actions} className="batch-panel">
      <dl className="batch-meta">
        <div><dt>Batch ID</dt><dd><code className="batch-id">{batch.batch_id}</code></dd></div>
        <div><dt>File</dt><dd className="cell-clip" title={batch.filename || ''}>{batch.filename || 'Untitled file'}</dd></div>
        <div><dt>Uploaded</dt><dd>{batch.created_at ? formatDateTime(batch.created_at) : '—'}</dd></div>
        <div><dt>Status</dt><dd><Badge meta={BATCH_META} value={batch.status} />
          {batch.completed_at && <span className="cell-muted"> · finished {formatRelative(batch.completed_at)}</span>}</dd></div>
      </dl>
      {refresh.error && <p className="field-error" role="alert">Refresh failed: {refresh.error.message}</p>}

      {batch.status === 'FAILED' ? (
        <div className="state" data-tone="error">
          <p className="state-title">The file was rejected ({batch.error_code})</p>
          <p>{batch.error_message}</p>
          <p className="cell-muted">No rows were created and nothing was processed.</p>
        </div>
      ) : (
        <>
          <div className="progress-block">
            <div className="progress-head">
              <span className="progress-pct num" data-testid="progress-pct">{pct}%</span>
              <span className="cell-muted">
                {processed} of {batch.valid_rows} valid row{batch.valid_rows === 1 ? '' : 's'} processed
                {batch.invalid_rows > 0 && ` · ${batch.invalid_rows} invalid skipped`}
              </span>
            </div>
            <div className="progress" role="progressbar" aria-label="Batch progress"
              aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct} data-active={active || undefined}>
              <span className="progress-fill" style={{ width: `${pct}%` }} />
            </div>
            {waitingForWorker && (
              <p className="field-hint working" role="status">
                <span className="spinner" aria-hidden="true" />
                Queued · waiting for the background worker to start (this can take up to a minute).
              </p>
            )}
          </div>
          <div className="stats batch-stats">
            <StatCard label="Total rows" value={batch.total_rows} meta={`${batch.valid_rows} valid`} />
            <StatCard label="Completed" value={batch.completed_rows} tone="lime" />
            <StatCard label="Processing" value={batch.processing_rows} tone="amber" meta="Now" />
            <StatCard label="Pending" value={batch.queued_rows} meta="Queued" />
            <StatCard label="Failed" value={batch.failed_rows} tone="red" meta="After retries" />
            <StatCard label="Invalid" value={batch.invalid_rows} tone="red" meta="Skipped, not processed" />
            <StatCard label="Duplicates" value={batch.duplicate_rows} meta="Linked to existing lead" />
          </div>
          <div style={{ margin: '16px 0' }}>
            <PipelineStrip total={batch.total_rows} segments={[
              { label: 'Completed', value: batch.completed_rows, color: 'var(--lime)' },
              { label: 'Processing', value: batch.processing_rows, color: 'var(--amber)' },
              { label: 'Pending', value: batch.queued_rows, color: 'var(--rule-strong)' },
              { label: 'Failed', value: batch.failed_rows, color: 'var(--red)' },
              { label: 'Invalid', value: batch.invalid_rows, color: 'rgba(240, 100, 100, 0.45)' },
            ]} />
          </div>
          {connection === 'reconnecting' && active && (
            <p className="field-hint" role="status">
              Connection to live updates was interrupted. Reconnecting and resuming from the last
              received event; processing continues on the server.
            </p>
          )}
          <BatchRows rows={rows} />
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
            <tr key={r.row_number} data-row-status={r.status}>
              <td className="num">
                {r.row_number}
                {r.line_number && <span className="cell-muted row-line">line {r.line_number}</span>}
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
                    <AppLink to={`/leads/${r.lead_id}`}>Lead {shortId(r.lead_id)}</AppLink>
                    {r.lead_status ? <StatusBadge value={r.lead_status} />
                      : <StatusBadge kind="processing" value={r.processing_status} />}
                    {r.is_duplicate && <span className="badge">Duplicate</span>}
                  </span>
                ) : null}
                {r.error_code && (
                  <span className={r.status === 'QUEUED' ? 'row-error row-error-soft'
                    : r.status === 'INVALID' ? 'row-error row-error-invalid' : 'row-error'}>
                    <span className="row-error-kind">
                      {r.status === 'INVALID' ? 'Validation' : r.status === 'QUEUED' ? 'Will retry' : 'Processing'}
                    </span>
                    <strong>{r.error_code}</strong> {r.error_message || ROW_ERROR_TEXT[r.error_code] || ''}
                  </span>
                )}
                {!r.lead_id && !r.error_code && (
                  <span className="cell-muted">{r.status === 'PROCESSING' ? 'Processing…' : 'Waiting for the worker'}</span>
                )}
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
