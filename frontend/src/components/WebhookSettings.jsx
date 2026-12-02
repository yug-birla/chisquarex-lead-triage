import { useState } from 'react';
import Panel from './Panel.jsx';
import { ErrorState, LoadingState } from './States.jsx';
import { saveWebhookSettings } from '../lib/api.js';
import { formatFullDateTime, formatRelative } from '../lib/format.js';

export const ADAPTER_LABELS = { generic: 'Generic JSON', discord: 'Discord', slack: 'Slack' };

/** Why a save failed, in words an operator can act on. */
export function describeSaveError(err) {
  switch (err?.code) {
    case 'OPERATOR_SECRET_REQUIRED':
      return 'Enter the operator secret to save changes.';
    case 'OPERATOR_SECRET_INVALID':
      return 'The operator secret is not valid. Nothing was changed.';
    case 'RATE_LIMITED':
      return 'Too many attempts. Wait a few minutes before trying again.';
    case 'WEBHOOK_URL_UNSAFE':
      return `Destination refused: ${err.message}`;
    case 'WEBHOOK_URL_INVALID':
      return `Invalid destination: ${err.message}`;
    case 'SERVICE_UNAVAILABLE':
      return err.message;
    default:
      return err?.message || 'The settings could not be saved.';
  }
}

/**
 * Destination form. The operator secret lives only in this component's state for the
 * duration of one submission: it is cleared after every attempt and never written to storage.
 */
export function WebhookForm({ settings, onSaved }) {
  const [url, setUrl] = useState('');
  const [enabled, setEnabled] = useState(settings.enabled);
  const [secret, setSecret] = useState('');
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null); // { tone: 'ok' | 'error', text }

  const trimmed = url.trim();
  const urlError = trimmed && !/^https:\/\//i.test(trimmed) ? 'The destination must start with https://' : null;
  const nothingToSave = !trimmed && enabled === settings.enabled;

  async function submit(event) {
    event.preventDefault();
    if (urlError || busy) return;
    const submittedSecret = secret;
    setSecret(''); // clear immediately: the value is only needed for this one request
    setBusy(true);
    setResult(null);
    try {
      const saved = await saveWebhookSettings(
        { url: trimmed ? trimmed : undefined, enabled },
        submittedSecret,
      );
      setUrl('');
      setResult({
        tone: 'ok',
        text: trimmed
          ? `Saved. New leads that qualify are sent to ${saved.destination_redacted}.`
          : `Saved. Delivery is ${saved.enabled ? 'enabled' : 'disabled'}.`,
      });
      onSaved?.(saved);
    } catch (err) {
      setResult({ tone: 'error', text: describeSaveError(err) });
    } finally {
      setBusy(false);
    }
  }

  async function removeDestination() {
    if (busy) return;
    const submittedSecret = secret;
    setSecret('');
    setBusy(true);
    setResult(null);
    try {
      const saved = await saveWebhookSettings({ url: null, enabled }, submittedSecret);
      setUrl('');
      setResult({ tone: 'ok', text: 'Destination removed. New deliveries will fail as not configured.' });
      onSaved?.(saved);
    } catch (err) {
      setResult({ tone: 'error', text: describeSaveError(err) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="webhook-form" onSubmit={submit} noValidate>
      <div className="field">
        <label className="field-label" htmlFor="webhook-url">Destination URL</label>
        <input id="webhook-url" className="input mono" type="url" inputMode="url" value={url}
          onChange={(e) => setUrl(e.target.value)} autoComplete="off" spellCheck={false}
          placeholder={settings.configured ? 'Leave empty to keep the saved destination' : 'https://webhook.site/your-unique-id'}
          aria-invalid={urlError ? 'true' : undefined} aria-describedby="webhook-url-help" />
        <span id="webhook-url-help" className={urlError ? 'field-error' : 'field-hint'}
          role={urlError ? 'alert' : undefined}>
          {urlError || 'HTTPS on port 443 only. Discord and Slack webhook URLs are detected and formatted automatically. The saved URL is never shown in full.'}
        </span>
      </div>

      <div className="switch-row">
        <button type="button" role="switch" aria-checked={enabled} className="switch"
          id="webhook-enabled" onClick={() => setEnabled((v) => !v)}>
          <span className="switch-thumb" aria-hidden="true" />
        </button>
        <label htmlFor="webhook-enabled" className="switch-label">
          <span className="cell-strong">{enabled ? 'Delivery enabled' : 'Delivery disabled'}</span>
          <span className="field-hint">
            {enabled ? 'Qualified leads are posted automatically.' : 'Deliveries fail as disabled and are not sent.'}
          </span>
        </label>
      </div>

      <div className="field">
        <label className="field-label" htmlFor="operator-secret">Operator secret</label>
        <input id="operator-secret" className="input mono" type="password" value={secret}
          onChange={(e) => setSecret(e.target.value)} autoComplete="off" spellCheck={false}
          aria-describedby="operator-secret-help" />
        <span id="operator-secret-help" className="field-hint">
          Required to change settings. Checked by the server, never stored in the browser.
        </span>
      </div>

      <div className="form-actions">
        <button type="submit" className="btn btn-primary" disabled={busy || !secret || nothingToSave || Boolean(urlError)}>
          {busy ? 'Saving…' : 'Save configuration'}
        </button>
        {settings.configured && (
          <button type="button" className="btn btn-ghost" disabled={busy || !secret} onClick={removeDestination}>
            Remove destination
          </button>
        )}
      </div>

      {result && (
        <p className="form-result" data-tone={result.tone} role={result.tone === 'error' ? 'alert' : 'status'}>
          {result.text}
        </p>
      )}
    </form>
  );
}

export function WebhookDestination({ settings }) {
  const stats = settings.recent_deliveries;
  const state = !settings.configured
    ? ['Not configured', 'amber']
    : settings.enabled ? ['Active', 'lime'] : ['Disabled', 'grey'];
  return (
    <>
      <div className="destination">
        <span className="destination-dot" data-tone={state[1]} aria-hidden="true" />
        <div className="destination-text">
          <span className="code destination-url">{settings.destination_redacted || 'No destination saved'}</span>
          <span className="cell-muted">
            {settings.configured ? ADAPTER_LABELS[settings.adapter] || settings.adapter : 'Qualified leads cannot be delivered'}
            {settings.updated_at && ` · updated ${formatRelative(settings.updated_at)}`}
          </span>
        </div>
        <span className="badge" data-tone={state[1]}>{state[0]}</span>
      </div>
      <dl className="delivery-stats" aria-label="Delivery statistics">
        {[
          ['Delivered', stats.delivered, 'lime'],
          ['Pending', stats.pending, 'amber'],
          ['Failed', stats.failed, 'red'],
          ['Attempts', stats.attempts, null],
        ].map(([label, value, tone]) => (
          <div key={label} className="delivery-stat" data-tone={tone || undefined}>
            <dt>{label}</dt>
            <dd className="num">{value}</dd>
          </div>
        ))}
      </dl>
      <p className="cell-muted delivery-foot">
        Last attempt {stats.last_attempt_at ? formatFullDateTime(stats.last_attempt_at) : 'never'} · last delivered{' '}
        {stats.last_delivered_at ? formatFullDateTime(stats.last_delivered_at) : 'never'}
      </p>
    </>
  );
}

export default function WebhookSettings({ query }) {
  const settings = query.data;
  return (
    <>
      <Panel title="Webhook destination" className="span-7"
        note="Where qualified leads are posted. Changes require the operator secret.">
        {query.error && !settings && <ErrorState error={query.error} onRetry={query.reload} />}
        {!settings && !query.error && <LoadingState rows={4} />}
        {settings && <WebhookForm settings={settings} onSaved={() => query.reload()} />}
      </Panel>
      <Panel title="Current destination" className="span-5"
        actions={<button type="button" className="btn btn-sm" onClick={query.reload}>Refresh</button>}>
        {settings && <WebhookDestination settings={settings} />}
        {!settings && !query.error && <LoadingState rows={3} />}
        {!settings && query.error && <p className="cell-muted">Unavailable.</p>}
      </Panel>
    </>
  );
}
