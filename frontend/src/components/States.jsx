export function LoadingState({ label = 'Loading', rows = 3 }) {
  return (
    <div role="status" aria-live="polite">
      <span className="visually-hidden">{label}</span>
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="skeleton" style={{ height: 18, marginBottom: 10, width: `${90 - i * 12}%` }} />
      ))}
    </div>
  );
}

export function EmptyState({ title, children, action }) {
  return (
    <div className="state">
      <p className="state-title">{title}</p>
      {children && <p>{children}</p>}
      {action}
    </div>
  );
}

export function ErrorState({ error, onRetry, title = 'This data could not be loaded' }) {
  const detail = error?.message || 'Unexpected error.';
  return (
    <div className="state" data-tone="error" role="alert">
      <p className="state-title">{title}</p>
      <p>
        {detail}
        {error?.requestId && <span className="cell-muted"> Request ID: {error.requestId}</span>}
      </p>
      {onRetry && (
        <button type="button" className="btn btn-sm" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  );
}
