import { AppLink } from '../lib/mode.jsx';

const ACCENTS = { lime: 'var(--lime)', amber: 'var(--amber)', red: 'var(--red)',
  approved: 'var(--approved)', grey: 'var(--rule-strong)' };

export default function StatCard({ label, value, meta, tone = 'grey', to }) {
  const style = { '--stat-accent': ACCENTS[tone] };
  const content = (
    <>
      <span className="stat-label">{label}</span>
      <span className="stat-value">{value}</span>
      {meta && <span className="stat-meta">{meta}</span>}
    </>
  );
  return to ? (
    <AppLink to={to} className="stat" style={style}>{content}</AppLink>
  ) : (
    <div className="stat" style={style}>{content}</div>
  );
}
