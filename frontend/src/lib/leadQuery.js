// Maps the Leads page URL (?status=…&page=…) to API parameters, so a refresh or shared link
// reproduces the same server-side filtered view.

export const FILTER_KEYS = [
  'status',
  'source',
  'intent',
  'processing_status',
  'q',
  'created_from',
  'created_to',
  'sort',
  'page',
  'page_size',
];

export const DEFAULT_PAGE_SIZE = 25;

export function readFilters(searchParams) {
  const filters = {};
  for (const key of FILTER_KEYS) {
    const value = searchParams.get(key);
    if (value) filters[key] = value;
  }
  return filters;
}

/** Date inputs give local calendar days; send the API exact local-day boundaries in ISO form. */
export function toApiParams(filters) {
  const params = { ...filters };
  if (filters.created_from) {
    params.created_from = new Date(`${filters.created_from}T00:00:00`).toISOString();
  }
  if (filters.created_to) {
    params.created_to = new Date(`${filters.created_to}T23:59:59.999`).toISOString();
  }
  if (!params.page_size) params.page_size = String(DEFAULT_PAGE_SIZE);
  return params;
}

/** New URL params after changing one filter; any filter change returns to page 1. */
export function updateFilters(searchParams, changes) {
  const next = new URLSearchParams(searchParams);
  for (const [key, value] of Object.entries(changes)) {
    if (value === undefined || value === null || value === '' || value === 'ALL') next.delete(key);
    else next.set(key, String(value));
  }
  if (!('page' in changes)) next.delete('page');
  return next;
}
