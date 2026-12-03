import { AppLink } from '../lib/mode.jsx';
import PageHeader from '../components/PageHeader.jsx';
import Panel from '../components/Panel.jsx';
import PipelineStrip from '../components/PipelineStrip.jsx';
import StatCard from '../components/StatCard.jsx';
import StatusBadge from '../components/StatusBadge.jsx';
import { EmptyState, ErrorState, LoadingState } from '../components/States.jsx';
import { getOverview } from '../lib/api.js';
import {
  INTENT_LABELS,
  SOURCE_LABELS,
  formatRelative,
  percent,
  shortId,
} from '../lib/format.js';
import { useApi } from '../lib/useApi.js';

const EVENT_TEXT = {
  PIPELINE_ERROR: 'Processing error',
  PIPELINE_UNRECOVERABLE: 'Processing failed after retries',
};

export default function OverviewPage() {
  const { data, error, loading, reload } = useApi((signal) => getOverview({ signal }), []);

  return (
    <>
      <PageHeader
        title="Pipeline overview"
        description="Counts come straight from the lead database. Select a number to open the matching list."
        actions={
          <>
            <button type="button" className="btn" onClick={reload} disabled={loading}>
              Refresh
            </button>
            <AppLink to="/intake" className="btn btn-primary">
              Submit a lead
            </AppLink>
          </>
        }
      />
      {error && !data && <ErrorState error={error} onRetry={reload} />}
      {!data && loading && <LoadingState label="Loading overview" rows={4} />}
      {data && <OverviewBody data={data} />}
    </>
  );
}

function OverviewBody({ data }) {
  const { counts, by_source: bySource, webhook } = data;
  const routed = counts.auto_qualified + counts.needs_review + counts.approved + counts.rejected;

  if (counts.total === 0) {
    return (
      <EmptyState
        title="No leads yet"
        action={
          <AppLink to="/intake" className="btn btn-primary">
            Submit the first lead
          </AppLink>
        }
      >
        Submit a message on the intake page or send one to POST /api/ingest. Results appear here
        as soon as they are stored.
      </EmptyState>
    );
  }

  const segments = [
    { label: 'Auto-qualified', value: counts.auto_qualified, color: 'var(--lime)' },
    { label: 'Needs review', value: counts.needs_review, color: 'var(--amber)' },
    { label: 'Approved', value: counts.approved, color: 'var(--approved)' },
    { label: 'Rejected', value: counts.rejected, color: 'var(--red)' },
  ];
  if (counts.total - routed > 0) {
    segments.push({ label: 'Not routed yet', value: counts.total - routed, color: 'var(--text-3)' });
  }
  const sourceMax = Math.max(1, ...Object.values(bySource));

  return (
    <>
      <section className="ledger" aria-labelledby="ledger-title">
        <div className="ledger-total">
          <span className="ledger-number" data-testid="total-leads">{counts.total}</span>
          <span className="ledger-caption" id="ledger-title">
            leads stored{counts.duplicate_submissions > 0 &&
              `, plus ${counts.duplicate_submissions} duplicate submission${counts.duplicate_submissions === 1 ? '' : 's'} linked`}
          </span>
        </div>
        <PipelineStrip segments={segments} total={counts.total} />
      </section>

      <div className="stats">
        <StatCard label="Auto-qualified" value={counts.auto_qualified} tone="lime"
          meta={percent(counts.auto_qualified, counts.total)} to="/leads?status=AUTO_QUALIFIED" />
        <StatCard label="Needs review" value={counts.needs_review} tone="amber"
          meta={percent(counts.needs_review, counts.total)} to="/leads?status=NEEDS_REVIEW" />
        <StatCard label="Approved" value={counts.approved} tone="approved"
          meta={percent(counts.approved, counts.total)} to="/leads?status=APPROVED" />
        <StatCard label="Rejected" value={counts.rejected} tone="red"
          meta={percent(counts.rejected, counts.total)} to="/leads?status=REJECTED" />
        <StatCard label="In progress" value={counts.processing} meta="Queued or processing" />
        <StatCard label="Processing failed" value={counts.processing_failed}
          tone={counts.processing_failed ? 'red' : 'grey'} meta="Routed to review"
          to="/leads?processing_status=FAILED" />
      </div>

      <div className="grid">
        <Panel title="Recent leads" className="span-8"
          actions={<AppLink to="/leads" className="btn btn-sm btn-ghost">View all leads</AppLink>}>
          <RecentLeads leads={data.recent_leads} />
        </Panel>
        <div className="span-4 side-stack">
          <Panel title="By source">
            <ul className="source-bars">
              {Object.entries(bySource).map(([source, value]) => (
                <li key={source} className="source-bar">
                  <span>{SOURCE_LABELS[source] || source}</span>
                  <span className="source-track" aria-hidden="true">
                    <span className="source-fill" style={{ display: 'block', width: `${(value / sourceMax) * 100}%` }} />
                  </span>
                  <span className="num cell-strong">{value}</span>
                </li>
              ))}
            </ul>
          </Panel>
          <Panel title="Webhook deliveries" note="Qualified and approved leads sent to your destination">
            <ul className="mini-list">
              <li><span>Waiting to send</span><span className="num cell-strong">{webhook.pending}</span></li>
              <li><span>Delivered</span><span className="num cell-strong">{webhook.delivered}</span></li>
              <li><span>Failed</span><span className="num cell-strong">{webhook.failed}</span></li>
            </ul>
          </Panel>
        </div>
        <Panel title="Recent processing failures" className="span-6">
          {data.recent_failures.length === 0 ? (
            <p className="cell-muted">No processing failures recorded.</p>
          ) : (
            <ul className="mini-list">
              {data.recent_failures.map((f) => (
                <li key={f.id}>
                  <span>
                    {EVENT_TEXT[f.event_type] || f.event_type.replace(/_/g, ' ').toLowerCase()}
                    {f.lead_id && (
                      <> on <AppLink to={`/leads/${f.lead_id}`}>{shortId(f.lead_id)}</AppLink></>
                    )}
                  </span>
                  <span className="cell-muted">{formatRelative(f.occurred_at)}</span>
                </li>
              ))}
            </ul>
          )}
        </Panel>
        <Panel title="Recent CSV batches" className="span-6">
          {data.recent_batches.length === 0 ? (
            <p className="cell-muted">No CSV batches have been uploaded.</p>
          ) : (
            <ul className="mini-list">
              {data.recent_batches.map((b) => (
                <li key={b.id}>
                  <span className="cell-clip">{b.filename || 'Untitled batch'}</span>
                  <span className="num">
                    {b.completed_rows}/{b.total_rows} rows, {b.status.toLowerCase()}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </Panel>
      </div>
    </>
  );
}

function RecentLeads({ leads }) {
  return (
    <div className="table-wrap" style={{ border: 0 }}>
      <table className="table">
        <thead>
          <tr>
            <th scope="col">Lead</th>
            <th scope="col" className="hide-sm">Contact / company</th>
            <th scope="col" className="hide-sm">Intent</th>
            <th scope="col">Status</th>
            <th scope="col">Received</th>
          </tr>
        </thead>
        <tbody>
          {leads.map((lead) => (
            <tr key={lead.lead_id}>
              <td><AppLink className="cell-id" to={`/leads/${lead.lead_id}`}>{shortId(lead.lead_id)}</AppLink></td>
              <td className="cell-clip hide-sm">
                <span className="cell-strong">{lead.contact_name || lead.company_name || '—'}</span>
                {lead.contact_name && lead.company_name && <span className="cell-muted">, {lead.company_name}</span>}
              </td>
              <td className="hide-sm">{INTENT_LABELS[lead.intent] || '—'}</td>
              <td><StatusBadge value={lead.status} /></td>
              <td className="cell-muted">{formatRelative(lead.created_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
