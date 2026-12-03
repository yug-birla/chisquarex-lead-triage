import { useState } from 'react';
import { useParams, useSearchParams } from 'react-router-dom';
import { AppLink } from '../lib/mode.jsx';
import { BackIcon, CheckIcon, CrossIcon } from '../components/Icons.jsx';
import KeyValue from '../components/KeyValue.jsx';
import PageHeader from '../components/PageHeader.jsx';
import Panel from '../components/Panel.jsx';
import ReviewEditor, { ENRICHMENT_BACKED, ReviewResult } from '../components/ReviewEditor.jsx';
import ReviewHistory from '../components/ReviewHistory.jsx';
import StatusBadge from '../components/StatusBadge.jsx';
import Timeline from '../components/Timeline.jsx';
import WebhookDelivery from '../components/WebhookDelivery.jsx';
import { ErrorState, LoadingState } from '../components/States.jsx';
import { getLead, getTrace } from '../lib/api.js';
import {
  INTENT_LABELS,
  SOURCE_LABELS,
  checkLabel,
  formatConfidence,
  formatFullDateTime,
  shortId,
} from '../lib/format.js';
import { useApi } from '../lib/useApi.js';

const FIELDS = [
  ['contact_name', 'Contact name'],
  ['email', 'Email'],
  ['company_name', 'Company'],
  ['company_domain', 'Company domain'],
  ['intent', 'Intent'],
  ['urgency', 'Urgency'],
  ['budget', 'Budget'],
  ['confidence_score', 'Confidence'],
  ['summary', 'Summary'],
];

function fieldValue(key, extraction) {
  const value = extraction?.[key];
  if (key === 'intent') return INTENT_LABELS[value] || value;
  if (key === 'confidence_score') return value === undefined ? null : formatConfidence(value);
  if (key === 'urgency') return value ? value.charAt(0) + value.slice(1).toLowerCase() : value;
  return value;
}

export default function LeadDetailPage() {
  const { leadId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = searchParams.get('tab') === 'trace' ? 'trace' : 'overview';
  const lead = useApi((signal) => getLead(leadId, { signal }), [leadId]);

  const crumbs = [{ label: 'Leads', to: '/leads' }, { label: shortId(leadId) }];

  if (lead.error) {
    const notFound = lead.error.status === 404;
    return (
      <>
        <PageHeader title={notFound ? 'Lead not found' : 'Lead'} crumbs={crumbs} />
        <ErrorState
          title={notFound ? 'No lead exists with this ID' : 'This lead could not be loaded'}
          error={notFound ? { message: 'Check the link or open the lead from the list.' } : lead.error}
          onRetry={notFound ? undefined : lead.reload}
        />
        <AppLink to="/leads" className="btn" style={{ alignSelf: 'flex-start' }}>
          <BackIcon size={16} /> Back to leads
        </AppLink>
      </>
    );
  }
  if (!lead.data) return <LoadingState label="Loading lead" rows={6} />;

  const data = lead.data;
  const subtitle = [data.contact_name, data.company_name].filter(Boolean).join(', ');

  return (
    <>
      <PageHeader
        crumbs={crumbs}
        title={
          <span className="detail-title">
            {shortId(data.lead_id)} <StatusBadge value={data.status} />
          </span>
        }
        description={`${subtitle ? `${subtitle}. ` : ''}Received ${formatFullDateTime(data.created_at)} by ${data.channel === 'FORM' ? 'web form' : data.channel === 'CSV' ? 'CSV upload' : 'API'}, source ${SOURCE_LABELS[data.source] || data.source}.`}
        actions={
          <AppLink to="/leads" className="btn">
            <BackIcon size={16} /> All leads
          </AppLink>
        }
      />

      <div className="tabs" role="tablist" aria-label="Lead sections">
        {[['overview', 'Details'], ['trace', 'Execution trace']].map(([value, label]) => (
          <button key={value} type="button" role="tab" className="tab" aria-selected={tab === value}
            onClick={() => setSearchParams(value === 'overview' ? {} : { tab: value })}>
            {label}
          </button>
        ))}
      </div>

      {tab === 'overview' ? <DetailBody data={data} onChange={lead.reload} /> : <TraceTab leadId={leadId} />}
    </>
  );
}

function DetailBody({ data, onChange }) {
  const email = data.enrichment_checks.find((c) => c.check_type === 'EMAIL_DOMAIN');
  const website = data.enrichment_checks.find((c) => c.check_type === 'WEBSITE');
  const p = data.processing;
  const [reviewResult, setReviewResult] = useState(null);
  const edited = new Set(
    data.reviewed && data.original_extraction
      ? FIELDS.map(([k]) => k).filter((k) => data.extracted?.[k] !== data.original_extraction[k])
      : [],
  );
  const unverified = ENRICHMENT_BACKED.filter((k) => edited.has(k));
  const label = (key, text) =>
    edited.has(key) ? (
      <>
        {text} <span className="badge review-tag" data-tone="lime">Reviewer</span>
      </>
    ) : text;

  return (
    <>
    {reviewResult && <ReviewResult result={reviewResult} />}
    {data.reviewable && !reviewResult && (
      <ReviewEditor key={data.updated_at} leadId={data.lead_id} base={data.extracted}
        onReviewed={(r) => { setReviewResult(r); onChange(); }} />
    )}
    <div className="detail-cols">
      <div className="stack">
        <Panel title="Lead fields"
          note={data.reviewed
            ? `Final values after human review (v${data.latest_review?.version ?? 1} by ${data.latest_review?.reviewer_label ?? 'reviewer'}). Fields marked Reviewer were changed by a human.`
            : 'Final values, currently identical to the AI extraction'}>
          {data.extracted ? (
            <KeyValue rows={FIELDS.map(([key, text]) => [label(key, text), fieldValue(key, data.extracted)])} />
          ) : (
            <p className="cell-muted">No extraction has been stored yet.</p>
          )}
        </Panel>

        <Panel title="Original message" note="Exactly as received">
          <pre className="code raw-text">{data.raw_text}</pre>
        </Panel>

        <Panel title="Original AI extraction" className="late-sm"
          actions={<span className="badge" data-tone="grey">Immutable · AI output</span>}
          note="Stored once and never edited. Reviewer changes are kept separately.">
          {data.original_extraction ? (
            <KeyValue rows={[
              ...FIELDS.map(([key, label]) => [label, fieldValue(key, data.original_extraction)]),
              ['Missing fields', data.original_extraction.missing_fields?.join(', ') || 'None'],
            ]} />
          ) : (
            <p className="cell-muted">No extraction stored.</p>
          )}
        </Panel>
      </div>
      <div className="stack">
        <Panel title="Routing decision" note="Computed by backend rules, not by the AI model">
          {data.status ? (
            <>
              <p className="reason">{data.routing_reason}</p>
              {data.routing_rules && <RuleList rules={data.routing_rules} />}
            </>
          ) : (
            <p className="cell-muted">This lead has not been routed yet.</p>
          )}
        </Panel>

        <Panel title="Verification" note="Live DNS/MX and website checks, run by the pipeline on the AI-extracted values">
          {unverified.length > 0 && (
            <p className="review-warning" role="note">
              The reviewer changed {unverified.map((k) => (k === 'email' ? 'the email' : 'the company domain')).join(' and ')}.
              The evidence below belongs to the original AI value; the corrected value has not been verified.
            </p>
          )}
          <EmailCheck check={email} />
          <WebsiteCheck check={website} />
        </Panel>

        <Panel title="Processing">
          <KeyValue rows={[
            ['Processing', <StatusBadge key="p" kind="processing" value={data.processing_status} />],
            ['Webhook', <StatusBadge key="w" kind="webhook" value={data.webhook_status} />],
            ['Extraction', p.extraction_outcome === 'FALLBACK' ? 'Fallback (no valid model output)' : p.extraction_outcome],
            ['Model', p.provider ? `${p.provider} / ${p.model}` : null],
            ['Backend corrections', p.normalizations.length ? p.normalizations.map((n) => n.code).join(', ') : 'None'],
            ['Run', p.run_status ? `${p.run_status.toLowerCase()} (${p.trigger?.toLowerCase()})` : null],
            ['Started', p.started_at && formatFullDateTime(p.started_at)],
            ['Finished', p.finished_at && formatFullDateTime(p.finished_at)],
            ['Submissions', `${data.submission_count} (${data.duplicate_count} duplicate${data.duplicate_count === 1 ? '' : 's'})`],
            ['External ID', data.external_id || 'None'],
            ['Lead ID', <span key="id" className="num">{data.lead_id}</span>],
          ]} />
        </Panel>

        {(data.reviewed || data.latest_review) && (
          <ReviewHistory leadId={data.lead_id} refreshKey={data.updated_at} />
        )}

        {data.status === 'REJECTED' && data.reviewed ? (
          <Panel title="Webhook delivery" note="Rejected leads are never sent">
            <p className="cell-muted">No webhook delivery was created for this lead.</p>
          </Panel>
        ) : (
          <WebhookDelivery key={data.updated_at} leadId={data.lead_id} leadWebhookStatus={data.webhook_status} onChange={onChange} />
        )}
      </div>
    </div>
    </>
  );
}

const GUARD_TEXT = {
  T0_EXTRACTION_FALLBACK: 'AI extraction failed, so the lead goes to review',
  T1_SPAM: 'Classified as spam',
  T1B_NO_WORDS: 'Input contains no words',
  T2_NO_ACTIONABLE_REQUEST: 'No actionable business request',
};

/** Rejection/fallback guards are summarized; qualification conditions are listed with ✓/✗. */
export function RuleList({ rules }) {
  const guards = rules.filter((r) => !r.rule.startsWith('T3_'));
  const fired = guards.find((r) => r.passed);
  const conditions = rules.filter((r) => r.rule.startsWith('T3_'));
  return (
    <ul className="rules" aria-label="Rules evaluated">
      <li data-passed={fired ? 'false' : 'true'}>
        {fired ? <CrossIcon size={16} /> : <CheckIcon size={16} />}
        <span>
          {fired
            ? `${GUARD_TEXT[fired.rule] || fired.rule} (${fired.detail})`
            : 'No rejection or fallback rule applied'}
        </span>
      </li>
      {conditions.map((r) => (
        <li key={r.rule} data-passed={String(r.passed)}>
          {r.passed ? <CheckIcon size={16} /> : <CrossIcon size={16} />}
          <span>
            <span className="visually-hidden">{r.passed ? 'Met: ' : 'Not met: '}</span>
            {r.detail}
          </span>
        </li>
      ))}
    </ul>
  );
}

/** Yes/No with a literal ✓/✗; colour says whether the answer is favourable for routing. */
function Bool({ value, good, unknown }) {
  if (value !== true && value !== false) return <span className="cell-muted">{checkLabel(value, { unknown })}</span>;
  return (
    <span className="bool" data-good={String(value === good)}>
      {value ? <CheckIcon size={14} /> : <CrossIcon size={14} />}
      {checkLabel(value)}
    </span>
  );
}

function Issues({ check }) {
  if (!check?.errors?.length) return null;
  return (
    <ul className="issue-list">
      {check.errors.map((e) => (
        <li key={e.code}>{e.message}</li>
      ))}
    </ul>
  );
}

function EmailCheck({ check }) {
  return (
    <div className="check">
      <div className="check-head">
        <h3>Email domain</h3>
        {check && <span className="cell-muted">{check.duration_ms} ms</span>}
      </div>
      {!check || check.status === 'SKIPPED' ? (
        <p className="cell-muted">Not checked: no email address was extracted.</p>
      ) : (
        <>
          <KeyValue rows={[
            ['Domain', check.target],
            ['DNS/MX valid', <Bool key="d" value={check.domain_valid} good={true} unknown="Unknown (lookup failed)" />],
            ['Free provider', <Bool key="f" value={check.is_free_email} good={false} />],
            ['Mail servers', check.mx_hosts?.length ? check.mx_hosts.join(', ') : null],
          ]} />
          <Issues check={check} />
        </>
      )}
    </div>
  );
}

function WebsiteCheck({ check }) {
  return (
    <div className="check">
      <div className="check-head">
        <h3>Company website</h3>
        {check && <span className="cell-muted">{check.duration_ms} ms</span>}
      </div>
      {!check || check.status === 'SKIPPED' ? (
        <p className="cell-muted">Not checked: no company domain was extracted.</p>
      ) : (
        <>
          <KeyValue rows={[
            ['Domain', check.target],
            ['Live', <Bool key="l" value={check.website_live} good={true} />],
            ['HTTP status', check.website_status_code],
            ['Page title', check.website_title],
            ['Final URL', check.final_url],
          ]} />
          <Issues check={check} />
        </>
      )}
    </div>
  );
}

function TraceTab({ leadId }) {
  const trace = useApi((signal) => getTrace(leadId, { signal }), [leadId]);
  if (trace.error) return <ErrorState error={trace.error} onRetry={trace.reload} />;
  if (!trace.data) return <LoadingState label="Loading execution trace" rows={6} />;
  const { timeline, submissions } = trace.data;
  return (
    <div className="grid">
      <Panel title="Execution trace" className="span-8"
        note="Every step below comes from a stored record. Times are when each record was saved.">
        <Timeline items={timeline} />
      </Panel>
      <Panel title="Submissions" className="span-4" note="Each message received for this lead">
        <ul className="mini-list">
          {submissions.map((s) => (
            <li key={s.id}>
              <span>
                {s.channel === 'FORM' ? 'Web form' : s.channel === 'CSV' ? 'CSV' : 'API'}
                {s.is_duplicate && <span className="cell-muted"> (duplicate)</span>}
              </span>
              <span className="cell-muted num">{formatFullDateTime(s.received_at)}</span>
            </li>
          ))}
        </ul>
      </Panel>
    </div>
  );
}
