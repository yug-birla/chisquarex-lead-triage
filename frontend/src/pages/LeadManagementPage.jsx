import { useEffect, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AppLink } from '../lib/mode.jsx';
import { DownloadIcon, SearchIcon } from '../components/Icons.jsx';
import PageHeader from '../components/PageHeader.jsx';
import Pagination from '../components/Pagination.jsx';
import StatusBadge from '../components/StatusBadge.jsx';
import { EmptyState, ErrorState, LoadingState } from '../components/States.jsx';
import { downloadExport, listLeads } from '../lib/api.js';
import { INTENT_LABELS, SOURCE_LABELS, formatConfidence, formatDateTime, shortId } from '../lib/format.js';
import { readFilters, toApiParams, updateFilters } from '../lib/leadQuery.js';
import { useApi } from '../lib/useApi.js';

const STATUS_TABS = [
  ['ALL', 'All'],
  ['AUTO_QUALIFIED', 'Auto-qualified'],
  ['NEEDS_REVIEW', 'Needs review'],
  ['APPROVED', 'Approved'],
  ['REJECTED', 'Rejected'],
];

export default function LeadManagementPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const filters = readFilters(searchParams);
  const apiParams = toApiParams(filters);
  const key = searchParams.toString();
  const { data, error, loading, reload } = useApi(
    (signal) => listLeads(apiParams, { signal }),
    [key],
  );

  const set = (changes) => setSearchParams(updateFilters(searchParams, changes));
  const activeStatus = filters.status || 'ALL';
  const hasFilters = Object.keys(filters).some((k) => !['page', 'page_size', 'sort'].includes(k));

  return (
    <>
      <PageHeader
        title="Leads"
        description="Search and filter every stored lead. Filters are kept in the address bar, so a refresh or a shared link shows the same view."
        actions={
          <ExportButton params={apiParams} />
        }
      />

      <div className="status-tabs" role="group" aria-label="Filter by status">
        {STATUS_TABS.map(([value, label]) => (
          <button key={value} type="button" className="chip" aria-pressed={activeStatus === value}
            onClick={() => set({ status: value })}>
            {label}
          </button>
        ))}
      </div>

      <FilterBar filters={filters} onChange={set} onClear={() => setSearchParams(new URLSearchParams())} />

      {error && <ErrorState error={error} onRetry={reload} />}
      {!error && !data && loading && <LoadingState label="Loading leads" rows={6} />}
      {data && (
        <>
          {data.items.length === 0 ? (
            activeStatus === 'NEEDS_REVIEW' && Object.keys(filters).filter((k) => !['page', 'page_size', 'sort', 'status'].includes(k)).length === 0 ? (
              <EmptyState title="Review queue is empty">
                No leads are waiting for a human decision. Leads routed to Needs review appear here.
              </EmptyState>
            ) : hasFilters ? (
              <EmptyState title="No leads match these filters"
                action={<button type="button" className="btn" onClick={() => setSearchParams(new URLSearchParams())}>Clear filters</button>}>
                Try a broader search or another status.
              </EmptyState>
            ) : (
              <EmptyState title="No leads yet"
                action={<AppLink className="btn btn-primary" to="/intake">Submit a lead</AppLink>}>
                Leads from the intake form, CSV uploads and the public API appear here.
              </EmptyState>
            )
          ) : (
            activeStatus === 'NEEDS_REVIEW'
              ? <ReviewQueueTable items={data.items} busy={loading} />
              : <LeadTable items={data.items} busy={loading} />
          )}
          <Pagination
            page={data.page}
            totalPages={data.total_pages}
            total={data.total}
            pageSize={data.page_size}
            onPage={(page) => set({ page })}
          />
        </>
      )}
    </>
  );
}

function FilterBar({ filters, onChange, onClear }) {
  const [query, setQuery] = useState(filters.q || '');

  // Keep the input in sync when the URL changes (back/forward, clear).
  useEffect(() => setQuery(filters.q || ''), [filters.q]);

  // Debounce search so typing does not fire a request per keystroke.
  useEffect(() => {
    if ((filters.q || '') === query) return undefined;
    const timer = setTimeout(() => onChange({ q: query.trim() }), 350);
    return () => clearTimeout(timer);
  }, [query]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className="panel" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
      <div className="filters">
        <label className="field">
          <span className="field-label">Search</span>
          <span className="search">
            <SearchIcon size={16} />
            <input className="input" type="search" value={query} maxLength={100}
              placeholder="Name, email, company or domain" onChange={(e) => setQuery(e.target.value)} />
          </span>
        </label>
        <Select label="Source" value={filters.source} onChange={(v) => onChange({ source: v })}
          options={Object.entries(SOURCE_LABELS)} />
        <Select label="Intent" value={filters.intent} onChange={(v) => onChange({ intent: v })}
          options={Object.entries(INTENT_LABELS)} />
        <Select label="Processing" value={filters.processing_status}
          onChange={(v) => onChange({ processing_status: v })}
          options={[['PENDING', 'Queued'], ['PROCESSING', 'Processing'], ['COMPLETED', 'Completed'], ['FAILED', 'Failed']]} />
      </div>
      <div className="filters-row-2">
        <label className="field">
          <span className="field-label">Received from</span>
          <input className="input" type="date" value={filters.created_from || ''}
            onChange={(e) => onChange({ created_from: e.target.value })} />
        </label>
        <label className="field">
          <span className="field-label">Received to</span>
          <input className="input" type="date" value={filters.created_to || ''}
            onChange={(e) => onChange({ created_to: e.target.value })} />
        </label>
        <Select label="Sort" value={filters.sort} allLabel="Newest first"
          onChange={(v) => onChange({ sort: v })} options={[['created_at_asc', 'Oldest first']]} />
        <button type="button" className="btn btn-ghost" onClick={onClear}>Clear filters</button>
      </div>
    </div>
  );
}

function Select({ label, value, onChange, options, allLabel = 'All' }) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      <select className="select" value={value || ''} onChange={(e) => onChange(e.target.value)}>
        <option value="">{allLabel}</option>
        {options.map(([v, text]) => (
          <option key={v} value={v}>{text}</option>
        ))}
      </select>
    </label>
  );
}

function LeadTable({ items, busy }) {
  return (
    <div className="table-wrap" aria-busy={busy}>
      <table className="table">
        <thead>
          <tr>
            <th scope="col">Lead</th>
            <th scope="col">Contact</th>
            <th scope="col">Company</th>
            <th scope="col">Intent</th>
            <th scope="col">Source</th>
            <th scope="col">Status</th>
            <th scope="col">Received</th>
            <th scope="col"><span className="visually-hidden">Actions</span></th>
          </tr>
        </thead>
        <tbody>
          {items.map((lead) => (
            <tr key={lead.lead_id}>
              <td>
                <AppLink className="cell-id" to={`/leads/${lead.lead_id}`} title={lead.lead_id}>
                  {shortId(lead.lead_id)}
                </AppLink>
              </td>
              <td className="cell-clip">
                <span className="cell-strong">{lead.contact_name || '—'}</span>
                {lead.email && <div className="cell-muted">{lead.email}</div>}
              </td>
              <td className="cell-clip">{lead.company_name || <span className="cell-muted">—</span>}</td>
              <td>{INTENT_LABELS[lead.intent] || '—'}</td>
              <td>{SOURCE_LABELS[lead.source] || lead.source}</td>
              <td><StatusBadge value={lead.status} /></td>
              <td className="cell-muted num">{formatDateTime(lead.created_at)}</td>
              <td>
                <AppLink className="btn btn-sm btn-ghost" to={`/leads/${lead.lead_id}`}>
                  View<span className="visually-hidden"> lead {shortId(lead.lead_id)}</span>
                </AppLink>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}


const MISSING_LABELS = {
  contact_name: 'Name', email: 'Email', company_name: 'Company', company_domain: 'Domain', budget: 'Budget',
};

/** Fact fields with no value on the lead (mirrors the backend's missing_fields rule). */
export function missingInfo(lead) {
  return Object.keys(MISSING_LABELS).filter((k) => lead[k] === null || lead[k] === undefined || lead[k] === '');
}

function ReviewQueueTable({ items, busy }) {
  return (
    <div className="table-wrap" aria-busy={busy}>
      <table className="table review-queue" aria-label="Review queue">
        <thead>
          <tr>
            <th scope="col">Lead</th>
            <th scope="col">Contact</th>
            <th scope="col">Company</th>
            <th scope="col">Intent</th>
            <th scope="col">Source</th>
            <th scope="col">Confidence</th>
            <th scope="col">Missing information</th>
            <th scope="col">Submitted</th>
            <th scope="col"><span className="visually-hidden">Review</span></th>
          </tr>
        </thead>
        <tbody>
          {items.map((lead) => {
            const missing = missingInfo(lead);
            return (
              <tr key={lead.lead_id}>
                <td data-label="Lead">
                  <AppLink className="cell-id" to={`/leads/${lead.lead_id}`} title={lead.lead_id}>{shortId(lead.lead_id)}</AppLink>
                </td>
                <td className="cell-clip" data-label="Contact">
                  <span className="cell-strong">{lead.contact_name || '—'}</span>
                  {lead.email && <div className="cell-muted">{lead.email}</div>}
                </td>
                <td className="cell-clip" data-label="Company">{lead.company_name || <span className="cell-muted">—</span>}</td>
                <td data-label="Intent">{INTENT_LABELS[lead.intent] || '—'}</td>
                <td data-label="Source">{SOURCE_LABELS[lead.source] || lead.source}</td>
                <td className="num" data-label="Confidence">
                  {lead.confidence_score === null || lead.confidence_score === undefined ? '—' : formatConfidence(lead.confidence_score)}
                </td>
                <td data-label="Missing">
                  {missing.length === 0 ? <span className="cell-muted">None</span> : (
                    <span className="missing-chips">
                      {missing.map((k) => <span key={k} className="badge" data-tone="amber">{MISSING_LABELS[k]}</span>)}
                    </span>
                  )}
                </td>
                <td className="cell-muted num" data-label="Submitted">{formatDateTime(lead.created_at)}</td>
                <td>
                  <AppLink className="btn btn-sm btn-primary" to={`/leads/${lead.lead_id}`}>
                    Review<span className="visually-hidden"> lead {shortId(lead.lead_id)}</span>
                  </AppLink>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** Authenticated CSV download (a plain link cannot carry the session token). */
function ExportButton({ params }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  async function download() {
    setBusy(true);
    setError(null);
    try {
      const { blob, name } = await downloadExport(params);
      const href = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = href;
      link.download = name;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(href), 1000);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <button type="button" className="btn" onClick={download} disabled={busy}>
        <DownloadIcon size={16} />
        {busy ? 'Preparing…' : 'Export CSV'}
      </button>
      {error && <span className="field-error" role="alert">{error}</span>}
    </>
  );
}
