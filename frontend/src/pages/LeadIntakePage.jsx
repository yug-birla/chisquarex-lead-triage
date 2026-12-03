import { useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { AppLink } from '../lib/mode.jsx';
import CopyButton from '../components/CopyButton.jsx';
import KeyValue from '../components/KeyValue.jsx';
import PageHeader from '../components/PageHeader.jsx';
import Panel from '../components/Panel.jsx';
import StatusBadge from '../components/StatusBadge.jsx';
import BulkUpload from './BulkUpload.jsx';
import { ingestLead } from '../lib/api.js';
import { API_BASE_URL } from '../lib/config.js';
import {
  INTENT_LABELS,
  SOURCE_LABELS,
  checkLabel,
  formatConfidence,
  shortId,
} from '../lib/format.js';

export const MAX_CHARS = 10000;

// Sample inputs from the assignment brief (synthetic data).
export const PRESETS = [
  {
    id: 'freightpulse',
    title: 'Logistics startup',
    description: 'Messy but legitimate, with company domain',
    source: 'email',
    text: 'fwd: hi!! got your contact from a friend. we run a 40-person logistics startup called FreightPulse (freightpulse.com) and our ops team is drowning in manual whatsapp orders. can we hop on a call this week? need to fix this before Q1. - Neha, neha@freightpulse.com',
  },
  {
    id: 'clinic',
    title: 'Clinic inquiry',
    description: 'Incomplete, personal Gmail address',
    source: 'email',
    text: 'hey do u guys build custom ai agents? we might need one for our clinic soon, let me know pricing. reach me at doc.rahul99@gmail.com',
  },
  {
    id: 'spam',
    title: 'Spam message',
    description: 'Promotional junk that should be rejected',
    source: 'form',
    text: 'BUY CHEAP FOLLOWERS NOW CLICK HERE!!!',
  },
];

const SOURCES = Object.entries(SOURCE_LABELS);

const TABS = [['single', 'Single lead'], ['csv', 'Bulk CSV upload'], ['api', 'Public API']];

const titleCase = (v) => (v ? v.charAt(0) + v.slice(1).toLowerCase() : v);

export default function LeadIntakePage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const requested = searchParams.get('tab');
  const tab = TABS.some(([value]) => value === requested) ? requested : 'single';
  return (
    <>
      <PageHeader
        title="Lead intake"
        description="Paste an inquiry to extract, verify and route it now, upload a CSV of many leads, or send leads from your own systems through the public API."
      />
      <div className="tabs" role="tablist" aria-label="Intake method">
        {TABS.map(([value, label]) => (
          <button key={value} type="button" role="tab" className="tab" aria-selected={tab === value}
            onClick={() => setSearchParams(value === 'single' ? {} : { tab: value })}>
            {label}
          </button>
        ))}
      </div>
      {tab === 'single' && <SingleLead />}
      {tab === 'csv' && <BulkUpload />}
      {tab === 'api' && <ApiIntegration />}
    </>
  );
}

function SingleLead() {
  const [source, setSource] = useState('email');
  const [text, setText] = useState('');
  const [externalId, setExternalId] = useState('');
  const [preset, setPreset] = useState(null);
  const [fieldError, setFieldError] = useState(null);
  const [state, setState] = useState({ status: 'idle', result: null, error: null });
  const textRef = useRef(null);
  const resultRef = useRef(null);

  const length = text.trim().length;
  const busy = state.status === 'loading';

  function applyPreset(p) {
    setPreset(p.id);
    setSource(p.source);
    setText(p.text);
    setFieldError(null);
  }

  async function submit(event) {
    event.preventDefault();
    if (!text.trim()) {
      setFieldError('Paste the message you want to process.');
      textRef.current?.focus();
      return;
    }
    if (length > MAX_CHARS) {
      setFieldError(`The message is ${length} characters; the limit is ${MAX_CHARS}.`);
      return;
    }
    setFieldError(null);
    setState({ status: 'loading', result: null, error: null });
    try {
      const result = await ingestLead({ source, raw_text: text, external_id: externalId.trim() });
      setState({ status: 'done', result, error: null });
      requestAnimationFrame(() => resultRef.current?.focus());
    } catch (error) {
      if (error.code === 'INVALID_RAW_TEXT' || error.code === 'RAW_TEXT_TOO_LONG') {
        setFieldError(error.message);
        setState({ status: 'idle', result: null, error: null });
      } else {
        setState({ status: 'error', result: null, error });
      }
    }
  }

  return (
    <>
      <div className="intake">
        <Panel title="Inquiry" as="section">
          <form className="intake-form" onSubmit={submit} noValidate>
            <div className="intake-row">
              <label className="field">
                <span className="field-label">Source</span>
                <select className="select" value={source} onChange={(e) => setSource(e.target.value)}>
                  {SOURCES.map(([value, label]) => (
                    <option key={value} value={value}>{label}</option>
                  ))}
                </select>
              </label>
              <label className="field">
                <span className="field-label">External ID (optional)</span>
                <input className="input" value={externalId} maxLength={128}
                  onChange={(e) => setExternalId(e.target.value)} placeholder="e.g. CRM-1042" />
              </label>
            </div>
            <div className="field">
              <label className="field-label" htmlFor="raw-text">Message</label>
              <textarea id="raw-text" ref={textRef} className="textarea" value={text}
                onChange={(e) => { setText(e.target.value); setPreset(null); }}
                placeholder="Paste an email, form submission, DM or call transcript"
                aria-invalid={Boolean(fieldError)} aria-describedby="raw-text-help raw-text-count" />
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12 }}>
                <span id="raw-text-help" className={fieldError ? 'field-error' : 'field-hint'} role={fieldError ? 'alert' : undefined}>
                  {fieldError || 'The text is treated as data only. Instructions inside it are ignored.'}
                </span>
                <span id="raw-text-count" className="counter num" data-over={length > MAX_CHARS}>
                  {length.toLocaleString()} / {MAX_CHARS.toLocaleString()}
                </span>
              </div>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 16, flexWrap: 'wrap' }}>
              <button type="submit" className="btn btn-primary" disabled={busy}>
                {busy ? 'Processing…' : 'Process lead'}
              </button>
              {busy && (
                <span className="working" role="status">
                  <span className="spinner" aria-hidden="true" />
                  Extracting fields and running live DNS and website checks. This usually takes 5 to 20 seconds.
                </span>
              )}
            </div>
          </form>
        </Panel>
        <Panel title="Try a sample" note="Fills the form; nothing is sent until you process it">
          <div className="presets">
            {PRESETS.map((p) => (
              <button key={p.id} type="button" className="preset" aria-pressed={preset === p.id}
                onClick={() => applyPreset(p)}>
                <span className="preset-title">{p.title}</span>
                <span className="preset-desc">{p.description}</span>
              </button>
            ))}
          </div>
        </Panel>
      </div>

      {state.status === 'error' && (
        <div className="state" data-tone="error" role="alert">
          <p className="state-title">The lead was not processed</p>
          <p>
            {state.error.message}
            {state.error.requestId && <span className="cell-muted"> Request ID: {state.error.requestId}</span>}
          </p>
        </div>
      )}
      {state.status === 'done' && (
        <div ref={resultRef} tabIndex={-1} style={{ outline: 'none' }}>
          <IngestResult result={state.result} />
        </div>
      )}
    </>
  );
}

function IngestResult({ result }) {
  if (result.accepted && result.duplicate) {
    // M15.1: anonymous resubmissions are acknowledged with ids only (no lead contents echoed).
    return (
      <Panel title="Result">
        <div className="result-head">
          <span className="badge">Duplicate of an existing lead</span>
          <AppLink className="btn" to={`/leads/${result.lead_id}`}>
            Open lead {shortId(result.lead_id)}
          </AppLink>
        </div>
        <p className="reason">
          This lead was already submitted, so it was recorded as a duplicate submission. Open the lead to see it.
        </p>
      </Panel>
    );
  }
  const ext = result.extracted;
  const enr = result.enrichment;
  const done = result.processing_status === 'COMPLETED';
  return (
    <Panel title="Result">
      <div className="result-head">
        <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
          <StatusBadge value={result.status} />
          {result.duplicate && <span className="badge">Duplicate of an existing lead</span>}
          {result.extraction_outcome === 'FALLBACK' && (
            <span className="badge" data-tone="amber">AI extraction failed; sent to review</span>
          )}
        </div>
        <AppLink className="btn" to={`/leads/${result.lead_id}`}>
          Open lead {shortId(result.lead_id)}
        </AppLink>
      </div>
      {done ? (
        <p className="reason">{result.routing_reason}</p>
      ) : (
        <p className="reason">
          Saved, but processing is still running in the background. Open the lead to follow its progress.
        </p>
      )}
      {ext && (
        <div className="result-grid">
          <div>
            <h3 className="subhead">Extracted fields</h3>
            <KeyValue rows={[
              ['Contact', ext.contact_name],
              ['Email', ext.email],
              ['Company', ext.company_name],
              ['Domain', ext.company_domain],
              ['Intent', INTENT_LABELS[ext.intent] || ext.intent],
              ['Urgency', titleCase(ext.urgency)],
              ['Budget', ext.budget],
              ['Confidence', formatConfidence(ext.confidence_score)],
              ['Summary', ext.summary],
            ]} />
          </div>
          <div>
            <h3 className="subhead">Verification</h3>
            <KeyValue rows={[
              ['DNS/MX valid', checkLabel(enr.domain_valid)],
              ['Free email', checkLabel(enr.is_free_email)],
              ['Website live', checkLabel(enr.website_live)],
              ['HTTP status', enr.website_live === null ? 'Not checked' : enr.website_status_code ?? 'No response'],
              ['Page title', enr.website_live === null ? 'Not checked' : enr.website_title ?? 'None'],
              ['Processing', <StatusBadge key="p" kind="processing" value={result.processing_status} />],
              ['Webhook', <StatusBadge key="w" kind="webhook" value={result.webhook_status} />],
            ]} />
            {enr.enrichment_errors.length > 0 && (
              <ul className="issue-list">
                {enr.enrichment_errors.map((e) => <li key={e}>{e}</li>)}
              </ul>
            )}
          </div>
        </div>
      )}
    </Panel>
  );
}

// ---------------------------------------------------------------- public API documentation

export function curlExample(baseUrl) {
  return [
    `curl -X POST "${baseUrl}/api/ingest" \\`,
    '  -H "Content-Type: application/json" \\',
    '  -H "X-Ingest-Key: $LEAD_INGEST_KEY" \\',
    `  -d '{"source": "email", "raw_text": "Hi, I am Rohan from Acme Logistics (rohan@acmelogistics.io). We need invoice automation. Budget $8k.", "external_id": "CRM-1042"}'`,
  ].join('\n');
}

const RESPONSE_EXAMPLE = `{
  "lead_id": "7c1f…",
  "status": "AUTO_QUALIFIED | NEEDS_REVIEW | REJECTED",
  "extracted": {
    "contact_name": "string | null",
    "email": "string | null",
    "company_name": "string | null",
    "company_domain": "string | null",
    "intent": "SALES | PARTNERSHIP | SUPPORT | SPAM | UNKNOWN",
    "urgency": "HIGH | MEDIUM | LOW",
    "budget": "string | null",
    "summary": "string",
    "confidence_score": 0.92,
    "missing_fields": []
  },
  "enrichment": {
    "domain_valid": true,
    "is_free_email": false,
    "website_live": true,
    "website_status_code": 200,
    "website_title": "string | null",
    "enrichment_errors": []
  },
  "routing_reason": "string",
  "submission_id": "uuid",
  "processing_status": "COMPLETED",
  "webhook_status": "PENDING | NOT_REQUIRED",
  "duplicate": false,
  "request_id": "req_…"
}`;

const ERRORS = [
  ['400', 'INVALID_RAW_TEXT', 'raw_text is missing, empty or not a string'],
  ['400', 'INVALID_SOURCE', 'source is not email, form, dm or transcript'],
  ['400', 'INVALID_JSON', 'The body is not a JSON object'],
  ['413', 'RAW_TEXT_TOO_LONG', 'raw_text is longer than 10,000 characters'],
  ['429', 'RATE_LIMITED', 'Too many requests; retry after the Retry-After seconds'],
  ['503', 'SERVICE_UNAVAILABLE', 'Storage is temporarily unavailable'],
];

function ApiIntegration() {
  const endpoint = `${API_BASE_URL}/api/ingest`;
  const curl = curlExample(API_BASE_URL);
  return (
    <div className="grid">
      <Panel title="Endpoint" className="span-12"
        note="No login or session needed. Each request is processed synchronously and returns the routed result.">
        <div className="endpoint">
          <span className="method">POST</span>
          <span style={{ flex: 1, minWidth: 0 }}>{endpoint}</span>
          <CopyButton text={endpoint} label="Copy URL" />
        </div>
      </Panel>
      <Panel title="Request body" className="span-5">
        <div className="table-wrap" style={{ border: 0 }}>
          <table className="table">
            <thead><tr><th scope="col">Field</th><th scope="col">Required</th><th scope="col">Notes</th></tr></thead>
            <tbody>
              <tr><td className="cell-strong">source</td><td>Yes</td><td>email, form, dm or transcript</td></tr>
              <tr><td className="cell-strong">raw_text</td><td>Yes</td><td>Non-empty string, up to 10,000 characters</td></tr>
              <tr><td className="cell-strong">external_id</td><td>No</td><td>Your own ID; repeats with the same text are treated as duplicates</td></tr>
            </tbody>
          </table>
        </div>
      </Panel>
      <Panel title="Try it with curl" className="span-7"
        note="Create a website ingest key in Settings. It can only submit leads to your workspace and gets an acknowledgement back, never lead data.">
        <div className="code-block">
          <pre className="code">{curl}</pre>
          <CopyButton text={curl} />
        </div>
      </Panel>
      <Panel title="Response" className="span-7" note="201 for a new lead, 200 for a duplicate, 202 if processing is still running">
        <pre className="code">{RESPONSE_EXAMPLE}</pre>
      </Panel>
      <Panel title="Errors" className="span-5" note="Every error uses the same JSON shape with a request_id">
        <div className="table-wrap" style={{ border: 0 }}>
          <table className="table">
            <thead><tr><th scope="col">HTTP</th><th scope="col">Code</th><th scope="col">When</th></tr></thead>
            <tbody>
              {ERRORS.map(([status, code, when]) => (
                <tr key={code}><td className="num">{status}</td><td className="cell-strong">{code}</td><td>{when}</td></tr>
              ))}
            </tbody>
          </table>
        </div>
        <p style={{ marginTop: 16 }}>
          <a href={`${API_BASE_URL}/api/docs`} target="_blank" rel="noreferrer">
            Open the interactive OpenAPI documentation
          </a>
        </p>
      </Panel>
    </div>
  );
}
