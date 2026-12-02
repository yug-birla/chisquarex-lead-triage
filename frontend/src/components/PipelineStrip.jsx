import { percent } from '../lib/format.js';

/** Proportional strip of real status counts; segments with zero leads are omitted. */
export default function PipelineStrip({ segments, total }) {
  const visible = segments.filter((s) => s.value > 0);
  return (
    <div>
      <div className="strip" role="img"
        aria-label={segments.map((s) => `${s.label}: ${s.value}`).join(', ')}>
        {visible.map((s) => (
          <span key={s.label} className="strip-seg"
            style={{ flexGrow: s.value, background: s.color }} title={`${s.label}: ${s.value}`} />
        ))}
      </div>
      <ul className="strip-legend" style={{ marginTop: 12 }}>
        {segments.map((s) => (
          <li key={s.label}>
            <span className="swatch" style={{ background: s.color }} aria-hidden="true" />
            {s.label} <strong>{s.value}</strong>
            <span className="cell-muted">{percent(s.value, total)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
