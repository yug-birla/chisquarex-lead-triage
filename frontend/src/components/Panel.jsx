export default function Panel({ title, note, actions, className = '', children, as: Tag = 'section' }) {
  const headingId = title ? `panel-${title.toLowerCase().replace(/[^a-z0-9]+/g, '-')}` : undefined;
  return (
    <Tag className={`panel ${className}`} aria-labelledby={headingId}>
      {(title || actions) && (
        <div className="panel-head">
          <div>
            {title && <h2 className="panel-title" id={headingId}>{title}</h2>}
            {note && <p className="panel-note">{note}</p>}
          </div>
          {actions}
        </div>
      )}
      {children}
    </Tag>
  );
}
