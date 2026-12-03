import { useMemo, useState } from 'react';
import Panel from './Panel.jsx';
import { reviewLead } from '../lib/api.js';
import { INTENT_LABELS } from '../lib/format.js';

export const EDITABLE = [
  ['contact_name', 'Contact name'],
  ['email', 'Email'],
  ['company_name', 'Company'],
  ['company_domain', 'Company domain'],
  ['intent', 'Intent'],
  ['urgency', 'Urgency'],
  ['budget', 'Budget'],
  ['summary', 'Summary'],
];
const LABELS = Object.fromEntries(EDITABLE);
/** Fields whose enrichment evidence (DNS/MX, website) was gathered for the AI value. */
export const ENRICHMENT_BACKED = ['email', 'company_domain'];
const URGENCY = [['HIGH', 'High'], ['MEDIUM', 'Medium'], ['LOW', 'Low']];
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const DOMAIN_RE = /^(https?:\/\/)?([a-z0-9-]+\.)+[a-z]{2,}(\/.*)?$/i;

const norm = (v) => (typeof v === 'string' ? v.trim().replace(/\s+/g, ' ') : v) || null;
const show = (v) => (v === null || v === undefined || v === '' ? '—' : String(v));

/** Client-side checks mirror the backend's; the server stays authoritative. */
export function validateEdits(values) {
  const errors = {};
  const email = norm(values.email);
  if (email && !EMAIL_RE.test(email)) errors.email = 'Enter a valid email address or leave it empty.';
  const domain = norm(values.company_domain);
  if (domain && !DOMAIN_RE.test(domain)) errors.company_domain = 'Enter a domain such as example.com.';
  if (!norm(values.summary)) errors.summary = 'A summary is required.';
  for (const [key] of EDITABLE) {
    const max = key === 'summary' ? 1000 : 300;
    if ((values[key] || '').length > max) errors[key] = `At most ${max} characters.`;
  }
  return errors;
}

/** [{field, before, after}] for fields whose normalized value differs from the AI/base value. */
export function diffEdits(base, values) {
  return EDITABLE.map(([key]) => ({ field: key, before: base?.[key] ?? null, after: norm(values[key]) }))
    .filter((c) => c.before !== c.after);
}

/**
 * Human review form: editable final fields beside the immutable AI values, a before/after
 * preview, a reviewer label, and Approve / Reject. Only changed fields are sent.
 */
export default function ReviewEditor({ leadId, base, onReviewed }) {
  const initial = useMemo(
    () => Object.fromEntries(EDITABLE.map(([k]) => [k, base?.[k] ?? ''])),
    [base],
  );
  const [values, setValues] = useState(initial);
  const [label, setLabel] = useState('Evaluator');
  const [submitted, setSubmitted] = useState(false);
  const [state, setState] = useState({ busy: null, error: null, result: null });

  const errors = validateEdits(values);
  const changes = diffEdits(base, values);
  const unverified = changes.filter((c) => ENRICHMENT_BACKED.includes(c.field));
  const invalid = Object.keys(errors).length > 0;
  const set = (key) => (e) => setValues((v) => ({ ...v, [key]: e.target.value }));

  async function submit(action) {
    setSubmitted(true);
    if (invalid) return;
    setState({ busy: action, error: null, result: null });
    try {
      const result = await reviewLead(leadId, {
        action,
        reviewer_label: label.trim(),
        edited_fields: Object.fromEntries(changes.map((c) => [c.field, c.after])),
      });
      setState({ busy: null, error: null, result });
      onReviewed?.(result);
    } catch (error) {
      setState({ busy: null, error, result: null });
    }
  }

  const fieldError = (key) => (submitted || values[key] !== initial[key]) && errors[key];
  const serverFields = state.error?.details?.fields || {};

  return (
    <Panel title="Human review" className="review-panel"
      note="Correct any field, then approve or reject. The original AI extraction is never changed; your edits are stored as a new review version.">
      <form className="review-form" noValidate onSubmit={(e) => e.preventDefault()}>
        <div className="review-fields">
          {EDITABLE.map(([key, text]) => {
            const edited = changes.some((c) => c.field === key);
            const err = fieldError(key) || serverFields[key];
            const id = `rv-${key}`;
            return (
              <div key={key} className={`field review-field${key === 'summary' ? ' review-field-wide' : ''}`} data-edited={edited}>
                <label className="field-label" htmlFor={id}>
                  {text}
                  {edited && <span className="badge review-tag" data-tone="lime">Edited by reviewer</span>}
                </label>
                {key === 'intent' || key === 'urgency' ? (
                  <select id={id} className="select" value={values[key] || ''} onChange={set(key)}>
                    {(key === 'intent' ? Object.entries(INTENT_LABELS) : URGENCY).map(([v, l]) => (
                      <option key={v} value={v}>{l}</option>
                    ))}
                  </select>
                ) : key === 'summary' ? (
                  <textarea id={id} className="textarea" rows={3} value={values[key] || ''} onChange={set(key)}
                    aria-invalid={Boolean(err)} />
                ) : (
                  <input id={id} className="input" value={values[key] || ''} onChange={set(key)}
                    type={key === 'email' ? 'email' : 'text'} aria-invalid={Boolean(err)}
                    placeholder="Not found — leave empty if unknown" />
                )}
                <span className="field-hint">AI value: {show(base?.[key])}</span>
                {err && <span className="field-error">{err}</span>}
              </div>
            );
          })}
        </div>

        <section className="change-preview" aria-label="Change preview">
          <h3 className="subhead">Change preview</h3>
          {changes.length === 0 ? (
            <p className="cell-muted">No changes. The lead will be reviewed with the AI values as they are.</p>
          ) : (
            <table className="table diff-table">
              <thead>
                <tr><th scope="col">Field</th><th scope="col">Before (AI)</th><th scope="col">After (reviewer)</th></tr>
              </thead>
              <tbody>
                {changes.map((c) => (
                  <tr key={c.field}>
                    <td>{LABELS[c.field]}</td>
                    <td><del className="diff-before">{show(c.before)}</del></td>
                    <td><ins className="diff-after">{show(c.after)}</ins></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {unverified.length > 0 && (
            <p className="review-warning" role="note">
              {unverified.map((c) => LABELS[c.field]).join(' and ')} corrected by the reviewer {unverified.length > 1 ? 'are' : 'is'} not
              verified. The DNS/MX and website evidence on this page was gathered for the AI value and is not re-run.
            </p>
          )}
        </section>

        <div className="review-actions">
          <label className="field review-label">
            <span className="field-label">Reviewer label</span>
            <input className="input" value={label} maxLength={80} onChange={(e) => setLabel(e.target.value)} />
          </label>
          <div className="review-buttons">
            <button type="button" className="btn btn-danger" disabled={Boolean(state.busy)} onClick={() => submit('REJECT')}>
              {state.busy === 'REJECT' ? 'Rejecting…' : 'Reject'}
            </button>
            <button type="button" className="btn btn-primary" disabled={Boolean(state.busy)} onClick={() => submit('APPROVE')}>
              {state.busy === 'APPROVE' ? 'Approving…' : changes.length ? 'Approve with edits' : 'Approve'}
            </button>
          </div>
        </div>
        {submitted && invalid && <p className="field-error" role="alert">Fix the highlighted fields before submitting.</p>}
        {state.error && (
          <p className="field-error" role="alert">
            {state.error.code === 'REVIEW_CONFLICT' || state.error.code === 'REVIEW_NOT_ALLOWED'
              ? `${state.error.message} Reload the page to see the current state.`
              : state.error.message}
          </p>
        )}
      </form>
    </Panel>
  );
}

/** Outcome message shown after a successful review (survives the lead reload). */
export function ReviewResult({ result: r }) {
  const approved = r.status === 'APPROVED';
  return (
    <p className="review-result" role="status" data-tone={approved ? 'lime' : 'red'}>
      {approved
        ? `Approved as review version ${r.review_version}. A lead.approved webhook delivery was created; its delivery status is tracked separately below.`
        : `Rejected as review version ${r.review_version}. No webhook delivery was created.`}
      {r.changes.length > 0 && ` ${r.changes.length} field${r.changes.length > 1 ? 's' : ''} changed by the reviewer.`}
    </p>
  );
}
