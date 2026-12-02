export default function Pagination({ page, totalPages, total, pageSize, onPage }) {
  const first = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const last = Math.min(total, page * pageSize);
  return (
    <nav className="pager" aria-label="Pagination">
      <span className="num">
        {total === 0 ? 'No leads' : `Showing ${first}–${last} of ${total}`}
      </span>
      <div className="pager-controls">
        <button type="button" className="btn btn-sm" onClick={() => onPage(page - 1)} disabled={page <= 1}>
          Previous
        </button>
        <span className="num" aria-current="page">
          Page {page} of {totalPages}
        </span>
        <button type="button" className="btn btn-sm" onClick={() => onPage(page + 1)}
          disabled={page >= totalPages}>
          Next
        </button>
      </div>
    </nav>
  );
}
