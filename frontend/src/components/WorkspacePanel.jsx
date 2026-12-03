import { useState } from 'react';
import Panel from './Panel.jsx';
import { ErrorState, LoadingState } from './States.jsx';
import {
  createIngestKey, createInvite, getWorkspace, joinWorkspace, listIngestKeys, revokeIngestKey,
} from '../lib/api.js';
import { useAuth } from '../lib/auth.jsx';
import { formatRelative } from '../lib/format.js';
import { useApi } from '../lib/useApi.js';

/** Members, invites and joining another workspace. */
export function MembersPanel() {
  const auth = useAuth();
  const ws = useApi((signal) => getWorkspace({ signal }), []);
  const [invite, setInvite] = useState(null);
  const [code, setCode] = useState('');
  const [message, setMessage] = useState(null);
  const isOwner = auth.workspace?.role === 'owner';

  async function makeInvite() {
    setMessage(null);
    try {
      setInvite(await createInvite());
    } catch (err) {
      setMessage({ tone: 'error', text: err.message });
    }
  }

  async function join(event) {
    event.preventDefault();
    setMessage(null);
    try {
      const result = await joinWorkspace(code.trim());
      setCode('');
      await auth.reloadAccount();
      auth.selectWorkspace(result.workspace_id);
    } catch (err) {
      setMessage({ tone: 'error', text: err.message });
    }
  }

  return (
    <Panel title="Workspace" className="span-7" note="Everyone in a workspace shares its leads, batches, reviews and webhook history.">
      {ws.error && <ErrorState error={ws.error} onRetry={ws.reload} />}
      {!ws.data && !ws.error && <LoadingState rows={3} />}
      {ws.data && (
        <ul className="mini-list" aria-label="Members">
          {ws.data.members.map((m) => (
            <li key={m.user_id}>
              <span className="cell-clip">{m.email || m.user_id}</span>
              <span className="badge" data-tone={m.role === 'owner' ? 'lime' : 'grey'}>{m.role}</span>
            </li>
          ))}
        </ul>
      )}
      <div className="form-actions">
        {isOwner && <button type="button" className="btn btn-sm" onClick={makeInvite}>Create invite code</button>}
      </div>
      {invite && (
        <div className="field">
          <span className="field-label">Invite code (shown once, valid 7 days, single use)</span>
          <code className="secret-once">{invite.code}</code>
        </div>
      )}
      <form className="form-actions" onSubmit={join}>
        <input className="input mono" aria-label="Invite code" placeholder="Have an invite code? Paste it here"
          value={code} onChange={(e) => setCode(e.target.value)} autoComplete="off" spellCheck={false} />
        <button type="submit" className="btn btn-sm" disabled={!code.trim()}>Join</button>
      </form>
      {message && <p className="form-result" data-tone={message.tone} role="alert">{message.text}</p>}
    </Panel>
  );
}

/** Website ingest keys: create-only credentials bound to this workspace. */
export function IngestKeysPanel() {
  const auth = useAuth();
  const keys = useApi((signal) => listIngestKeys({ signal }), []);
  const [label, setLabel] = useState('Website');
  const [created, setCreated] = useState(null);
  const [error, setError] = useState(null);
  const isOwner = auth.workspace?.role === 'owner';

  async function create(event) {
    event.preventDefault();
    setError(null);
    try {
      setCreated(await createIngestKey(label.trim() || 'Website'));
      keys.reload();
    } catch (err) {
      setError(err.message);
    }
  }

  async function revoke(id) {
    setError(null);
    try {
      await revokeIngestKey(id);
      keys.reload();
    } catch (err) {
      setError(err.message);
    }
  }

  return (
    <Panel title="Website ingest keys" className="span-5"
      note="Send leads from your own website with the X-Ingest-Key header. A key can only submit new leads to this workspace; it can never read or export them.">
      {keys.error && <ErrorState error={keys.error} onRetry={keys.reload} />}
      {!keys.data && !keys.error && <LoadingState rows={2} />}
      {keys.data && (
        <ul className="mini-list" aria-label="Ingest keys">
          {keys.data.items.length === 0 && <li><span className="cell-muted">No keys yet.</span></li>}
          {keys.data.items.map((k) => (
            <li key={k.id}>
              <span className="cell-clip">{k.label} · <span className="mono">{k.key_prefix}…</span>
                {k.last_used_at ? ` · used ${formatRelative(k.last_used_at)}` : ''}</span>
              {k.revoked_at
                ? <span className="badge" data-tone="grey">revoked</span>
                : isOwner && <button type="button" className="btn btn-sm btn-ghost" onClick={() => revoke(k.id)}>Revoke</button>}
            </li>
          ))}
        </ul>
      )}
      {isOwner && (
        <form className="form-actions" onSubmit={create}>
          <input className="input" aria-label="Key label" value={label} maxLength={80}
            onChange={(e) => setLabel(e.target.value)} />
          <button type="submit" className="btn btn-sm">Create key</button>
        </form>
      )}
      {created && (
        <div className="field">
          <span className="field-label">New key for “{created.label}” (shown once; store it in your website's server config)</span>
          <code className="secret-once">{created.key}</code>
        </div>
      )}
      {error && <p className="form-result" data-tone="error" role="alert">{error}</p>}
    </Panel>
  );
}
