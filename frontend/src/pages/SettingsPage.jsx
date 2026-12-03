import PageHeader from '../components/PageHeader.jsx';
import Panel from '../components/Panel.jsx';
import { ErrorState, LoadingState } from '../components/States.jsx';
import WebhookSettings from '../components/WebhookSettings.jsx';
import { IngestKeysPanel, MembersPanel } from '../components/WorkspacePanel.jsx';
import { useAuth } from '../lib/auth.jsx';
import { useMode } from '../lib/mode.jsx';
import { getReadiness, getWebhookSettings } from '../lib/api.js';
import { API_BASE_URL } from '../lib/config.js';
import { useApi } from '../lib/useApi.js';

const CHECKS = [
  ['db', 'Lead database', (v) => (v === 'ok' ? ['Connected', 'lime'] : [v === 'not_configured' ? 'Not configured' : 'Unreachable', 'red'])],
  ['migrations', 'Database schema', (v) => (v === 'ok' ? ['Up to date', 'lime'] : [v || 'Unknown', 'amber'])],
  ['llm_configured', 'AI extraction providers', (v) => (v ? ['Configured', 'lime'] : ['Not configured', 'red'])],
  ['webhook_configured', 'Outbound webhook destination', (v) => (v ? ['Configured', 'lime'] : v === false ? ['Not set', 'amber'] : ['Unknown', 'grey'])],
];

export default function SettingsPage() {
  const ready = useApi((signal) => getReadiness({ signal }), []);
  const webhook = useApi((signal) => getWebhookSettings({ signal }), []);
  const auth = useAuth();
  const { mode } = useMode();
  const isPublic = mode === 'public';
  return (
    <>
      <PageHeader title="Settings" description={isPublic
        ? 'Outbound webhook delivery for the shared evaluation workspace, and the live status of the services this dashboard depends on.'
        : 'Your workspace, its members and ingest keys, outbound webhook delivery, and the live status of the services this dashboard depends on.'} />
      <div className="grid">
        {!isPublic && <MembersPanel />}
        {!isPublic && <IngestKeysPanel />}
        <WebhookSettings query={webhook} canEdit={isPublic || auth.workspace?.role === 'owner'} />
        <Panel title="System status" className="span-7"
          actions={<button type="button" className="btn btn-sm" onClick={ready.reload}>Check again</button>}>
          {ready.error && <ErrorState error={ready.error} onRetry={ready.reload} />}
          {!ready.data && !ready.error && <LoadingState rows={4} />}
          {ready.data && (
            <ul className="mini-list">
              {CHECKS.map(([key, label, describe]) => {
                const [text, tone] = describe(ready.data.checks[key]);
                return (
                  <li key={key}>
                    <span>{label}</span>
                    <span className="badge" data-tone={tone}>{text}</span>
                  </li>
                );
              })}
            </ul>
          )}
        </Panel>
        <Panel title="API" className="span-5">
          <ul className="mini-list">
            <li><span>Base URL</span><span className="cell-clip">{API_BASE_URL}</span></li>
            <li><span>Documentation</span><a href={`${API_BASE_URL}/api/docs`} target="_blank" rel="noreferrer">OpenAPI docs</a></li>
          </ul>
        </Panel>
      </div>
    </>
  );
}
