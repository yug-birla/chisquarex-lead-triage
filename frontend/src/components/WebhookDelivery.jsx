import { useEffect, useRef, useState } from 'react';
import Panel from './Panel.jsx';
import StatusBadge from './StatusBadge.jsx';
import { ErrorState, LoadingState } from './States.jsx';
import { getWebhookAttempts, retryWebhook } from '../lib/api.js';
import { formatFullDateTime, formatRelative } from '../lib/format.js';
import { useApi } from '../lib/useApi.js';
import { ADAPTER_LABELS } from './WebhookSettings.jsx';

const POLL_MS = 3000;
const MAX_POLLS = 20;

const ERROR_TEXT = {
  WEBHOOK_NOT_CONFIGURED: 'No destination was configured',
  WEBHOOK_DISABLED: 'Delivery was disabled in Settings',
  UNSAFE_DESTINATION: 'Destination refused by the SSRF policy',
  HTTP_REDIRECT: 'Destination redirected (redirects are not followed)',
  TIMEOUT: 'No response within 10 s',
  CONNECTION_FAILED: 'Could not connect',
  DNS_FAILED: 'Host could not be resolved',
  TLS_ERROR: 'TLS handshake failed',
  ATTEMPTS_EXHAUSTED: 'The final attempt never reported back',
};

function outcome(attempt) {
  const ok = attempt.status_code >= 200 && attempt.status_code < 300;
  if (ok) return { tone: 'lime', label: `HTTP ${attempt.status_code}` };
  if (attempt.status_code) return { tone: 'red', label: `HTTP ${attempt.status_code}` };
  return { tone: 'red', label: attempt.error_code || 'Error' };
}

/** What a PENDING delivery is actually waiting for. Never implies success. */
function pendingText(delivery) {
  if (delivery.attempt_in_progress && !delivery.next_attempt_at) return 'Queued for its first attempt.';
  if (delivery.next_attempt_at) {
    const due = new Date(delivery.next_attempt_at);
    return due > new Date()
      ? `Not delivered yet. Next attempt ${formatRelative(delivery.next_attempt_at)}.`
      : 'Not delivered yet. The next attempt is due now.';
  }
  return 'Not delivered yet.';
}

export default function WebhookDelivery({ leadId, leadWebhookStatus, onChange }) {
  const query = useApi((signal) => getWebhookAttempts(leadId, { signal }), [leadId]);
  const [retry, setRetry] = useState({ busy: false, message: null, tone: null });
  const polls = useRef(0);

  const latest = query.data?.deliveries?.[0];
  const pending = latest?.delivery.status === 'PENDING';

  useEffect(() => {
    if (!pending || query.loading || polls.current >= MAX_POLLS) return undefined;
    const timer = setTimeout(() => {
      polls.current += 1;
      query.reload();
    }, POLL_MS);
    return () => clearTimeout(timer);
  }, [pending, query.loading, query.data]); // eslint-disable-line react-hooks/exhaustive-deps

  const previousStatus = useRef(latest?.delivery.status);
  useEffect(() => {
    const status = latest?.delivery.status;
    if (previousStatus.current && status && status !== previousStatus.current) onChange?.();
    previousStatus.current = status;
  }, [latest?.delivery.status]); // eslint-disable-line react-hooks/exhaustive-deps

  async function requestRetry() {
    setRetry({ busy: true, message: null, tone: null });
    try {
      await retryWebhook(leadId);
      polls.current = 0;
      setRetry({ busy: false, tone: 'ok', message: 'Retry queued. The status below updates when the attempt finishes.' });
      query.reload();
      onChange?.();
    } catch (err) {
      setRetry({
        busy: false,
        tone: 'error',
        message: err.code === 'WEBHOOK_RETRY_NOT_ALLOWED' ? `${err.message} Refreshing…` : err.message,
      });
      query.reload();
    }
  }

  const notRequired = !latest && leadWebhookStatus === 'NOT_REQUIRED';

  return (
    <Panel title="Webhook delivery" note="Outbound POST of this lead to the configured destination"
      actions={latest?.delivery.retry_allowed && (
        <button type="button" className="btn btn-sm btn-primary" onClick={requestRetry} disabled={retry.busy}>
          {retry.busy ? 'Retrying…' : 'Retry delivery'}
        </button>
      )}>
      {query.error && !query.data && <ErrorState error={query.error} onRetry={query.reload} />}
      {!query.data && !query.error && <LoadingState label="Loading webhook deliveries" rows={3} />}
      {query.data && notRequired && (
        <p className="cell-muted">Not required: only auto-qualified and approved leads are delivered.</p>
      )}
      {query.data && !latest && !notRequired && <p className="cell-muted">No delivery has been created yet.</p>}
      {latest && <DeliveryBody entry={latest} />}
      {retry.message && (
        <p className="form-result" data-tone={retry.tone} role={retry.tone === 'error' ? 'alert' : 'status'}>
          {retry.message}
        </p>
      )}
    </Panel>
  );
}

function DeliveryBody({ entry }) {
  const { delivery, attempts } = entry;
  const destination = attempts.find((a) => a.destination_redacted)?.destination_redacted;
  const adapter = attempts.find((a) => a.adapter)?.adapter;
  return (
    <div className="delivery">
      <div className="delivery-head">
        <StatusBadge kind="webhook" value={delivery.status} />
        <span className="cell-muted">
          {delivery.status === 'DELIVERED' && `Delivered ${formatFullDateTime(delivery.delivered_at)}`}
          {delivery.status === 'PENDING' && pendingText(delivery)}
          {delivery.status === 'FAILED' &&
            `Failed after ${delivery.attempt_count} attempt${delivery.attempt_count === 1 ? '' : 's'}: ${ERROR_TEXT[delivery.last_error_code] || delivery.last_error_code || 'unknown error'}.`}
        </span>
      </div>
      <dl className="kv delivery-kv">
        <dt>Destination</dt>
        <dd>{destination ? <span className="destination-url">{destination}</span> : <span className="missing">Not attempted yet</span>}</dd>
        <dt>Format</dt>
        <dd>{adapter ? ADAPTER_LABELS[adapter] : '—'}</dd>
        <dt>Event</dt>
        <dd className="num">{delivery.event_type}</dd>
        <dt>Event ID</dt>
        <dd className="num delivery-id">{delivery.id}</dd>
        <dt>Created</dt>
        <dd>{formatFullDateTime(delivery.created_at)}</dd>
      </dl>

      <h3 className="attempts-title">Attempts ({attempts.length})</h3>
      {attempts.length === 0 ? (
        <p className="cell-muted">No attempt has been made yet.</p>
      ) : (
        <ol className="attempts" aria-label="Delivery attempts">
          {attempts.map((a) => {
            const o = outcome(a);
            return (
              <li key={a.attempt_no} className="attempt">
                <div className="attempt-line">
                  <span className="attempt-no num">#{a.attempt_no}</span>
                  <span className="badge" data-tone={o.tone}>{o.label}</span>
                  <span className="cell-muted">{a.trigger === 'MANUAL' ? 'manual retry' : 'automatic'}</span>
                  <span className="cell-muted num attempt-time">
                    {formatFullDateTime(a.started_at)}{a.duration_ms != null && ` · ${a.duration_ms} ms`}
                  </span>
                </div>
                {(a.error_message || a.error_code) && o.tone === 'red' && (
                  <p className="attempt-error">{ERROR_TEXT[a.error_code] || a.error_message}</p>
                )}
                {a.response_excerpt && (
                  <details className="attempt-response">
                    <summary>Response body</summary>
                    <pre className="code">{a.response_excerpt}</pre>
                  </details>
                )}
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}
