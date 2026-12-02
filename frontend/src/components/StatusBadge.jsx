import { PROCESSING_META, STATUS_META, WEBHOOK_META } from '../lib/format.js';

const KINDS = { lead: STATUS_META, processing: PROCESSING_META, webhook: WEBHOOK_META };

export default function StatusBadge({ value, kind = 'lead' }) {
  if (!value) {
    return <span className="badge" data-tone="grey">Not routed yet</span>;
  }
  const meta = KINDS[kind][value] || { label: value, tone: 'grey' };
  return (
    <span className="badge" data-tone={meta.tone}>
      {meta.label}
    </span>
  );
}
