import Panel from './Panel.jsx';
import StatusBadge from './StatusBadge.jsx';
import { ErrorState, LoadingState } from './States.jsx';
import { EDITABLE, ENRICHMENT_BACKED } from './ReviewEditor.jsx';
import { getReviewHistory } from '../lib/api.js';
import { formatFullDateTime } from '../lib/format.js';
import { useApi } from '../lib/useApi.js';

const LABELS = Object.fromEntries(EDITABLE);
const show = (v) => (v === null || v === undefined || v === '' ? '—' : String(v));

/** Append-only review versions, newest first. */
export default function ReviewHistory({ leadId, refreshKey }) {
  const history = useApi((signal) => getReviewHistory(leadId, { signal }), [leadId, refreshKey]);
  if (history.error) return <ErrorState error={history.error} onRetry={history.reload} />;
  if (!history.data) return <LoadingState label="Loading review history" rows={2} />;
  const versions = history.data.review_versions;
  if (!versions.length) return null;
  return (
    <Panel title="Review history" note="Every review is a new, immutable version. Earlier versions are never overwritten.">
      <ol className="review-history">
        {versions.map((v) => (
          <li key={v.id} className="review-version">
            <div className="review-version-head">
              <span className="num">v{v.version}</span>
              <StatusBadge value={v.action === 'APPROVE' ? 'APPROVED' : 'REJECTED'} />
              <span className="cell-strong">{v.reviewer_label}</span>
              <span className="cell-muted num">{formatFullDateTime(v.created_at)}</span>
            </div>
            <p className="cell-muted">
              From {v.previous_lead_status === 'NEEDS_REVIEW' ? 'Needs review' : v.previous_lead_status}.{' '}
              {v.action === 'APPROVE'
                ? v.delivery_id ? `Webhook delivery ${v.delivery_status?.toLowerCase() ?? 'created'}.` : 'No delivery.'
                : 'No webhook delivery (rejected).'}
            </p>
            {v.changes.length === 0 ? (
              <p className="cell-muted">No field changes; AI values accepted as they were.</p>
            ) : (
              <ul className="review-changes">
                {v.changes.map((c) => (
                  <li key={c.field}>
                    <span className="cell-strong">{LABELS[c.field] || c.field}</span>:{' '}
                    <del className="diff-before">{show(c.before)}</del> → <ins className="diff-after">{show(c.after)}</ins>
                    {ENRICHMENT_BACKED.includes(c.field) && <span className="badge review-tag" data-tone="amber">Not verified</span>}
                  </li>
                ))}
              </ul>
            )}
          </li>
        ))}
      </ol>
    </Panel>
  );
}
