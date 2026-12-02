// Display helpers. All lead text is rendered as plain React text (never as HTML).

export const STATUS_META = {
  AUTO_QUALIFIED: { label: 'Auto-qualified', tone: 'lime' },
  NEEDS_REVIEW: { label: 'Needs review', tone: 'amber' },
  APPROVED: { label: 'Approved', tone: 'approved' },
  REJECTED: { label: 'Rejected', tone: 'red' },
};

export const PROCESSING_META = {
  PENDING: { label: 'Queued', tone: 'grey' },
  PROCESSING: { label: 'Processing', tone: 'amber' },
  COMPLETED: { label: 'Completed', tone: 'lime' },
  FAILED: { label: 'Processing failed', tone: 'red' },
};

export const WEBHOOK_META = {
  NOT_REQUIRED: { label: 'Not required', tone: 'grey' },
  PENDING: { label: 'Delivery pending', tone: 'amber' },
  DELIVERED: { label: 'Delivered', tone: 'lime' },
  FAILED: { label: 'Delivery failed', tone: 'red' },
};

export const INTENT_LABELS = {
  SALES: 'Sales',
  PARTNERSHIP: 'Partnership',
  SUPPORT: 'Support',
  SPAM: 'Spam',
  UNKNOWN: 'Unknown',
};

export const SOURCE_LABELS = { email: 'Email', form: 'Form', dm: 'DM', transcript: 'Transcript' };

/** Short, readable lead reference derived from the UUID (display only). */
export function shortId(uuid) {
  if (!uuid) return '';
  return `LD-${uuid.replace(/-/g, '').slice(0, 6).toUpperCase()}`;
}

const dateTime = new Intl.DateTimeFormat(undefined, {
  day: '2-digit',
  month: 'short',
  hour: '2-digit',
  minute: '2-digit',
});
const fullDateTime = new Intl.DateTimeFormat(undefined, {
  day: '2-digit',
  month: 'short',
  year: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
});
const timeOnly = new Intl.DateTimeFormat(undefined, {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
});

function toDate(value) {
  if (!value) return null;
  const date = value instanceof Date ? value : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export const formatDateTime = (v) => (toDate(v) ? dateTime.format(toDate(v)) : '—');
export const formatFullDateTime = (v) => (toDate(v) ? fullDateTime.format(toDate(v)) : '—');
export const formatTime = (v) => (toDate(v) ? timeOnly.format(toDate(v)) : '');

export function formatRelative(value, now = new Date()) {
  const date = toDate(value);
  if (!date) return '—';
  const seconds = Math.round((now - date) / 1000);
  if (seconds < 45) return 'just now';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  return formatDateTime(date);
}

export function formatConfidence(value) {
  if (value === null || value === undefined) return '—';
  return Number(value).toFixed(2);
}

export function percent(part, total) {
  if (!total) return '0%';
  return `${Math.round((part / total) * 100)}%`;
}

/** Display text for a nullable boolean check: null means "not checked", never "no". */
export function checkLabel(value, { yes = 'Yes', no = 'No', unknown = 'Not checked' } = {}) {
  if (value === true) return yes;
  if (value === false) return no;
  return unknown;
}
