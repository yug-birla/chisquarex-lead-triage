/** Definition list. Values are rendered as text; null shows an explicit "missing" marker. */
export default function KeyValue({ rows }) {
  return (
    <dl className="kv">
      {rows.map(([label, value]) => (
        <div key={label} style={{ display: 'contents' }}>
          <dt>{label}</dt>
          <dd>{value === null || value === undefined || value === '' ? <span className="missing">Not found</span> : value}</dd>
        </div>
      ))}
    </dl>
  );
}
