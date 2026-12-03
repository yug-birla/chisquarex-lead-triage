import { checkLabel, formatConfidence, percent, shortId } from './format.js';
import { readFilters, toApiParams, updateFilters } from './leadQuery.js';
import { exportPath } from './api.js';

describe('format helpers', () => {
  it('derives a short display ID from the UUID', () => {
    expect(shortId('7c1f2a3b-4c5d-4e6f-8a9b-0c1d2e3f4a5b')).toBe('LD-7C1F2A');
  });
  it('never shows an unchecked value as a negative', () => {
    expect(checkLabel(true)).toBe('Yes');
    expect(checkLabel(false)).toBe('No');
    expect(checkLabel(null)).toBe('Not checked');
  });
  it('formats confidence and percentages', () => {
    expect(formatConfidence(0.9)).toBe('0.90');
    expect(formatConfidence(null)).toBe('—');
    expect(percent(1, 3)).toBe('33%');
    expect(percent(0, 0)).toBe('0%');
  });
});

describe('lead query mapping', () => {
  it('reads only known filter keys from the URL', () => {
    const filters = readFilters(new URLSearchParams('status=REJECTED&evil=1&q=acme'));
    expect(filters).toEqual({ status: 'REJECTED', q: 'acme' });
  });
  it('resets to page 1 when a filter changes and drops "ALL"', () => {
    const next = updateFilters(new URLSearchParams('status=REJECTED&page=3'), { status: 'ALL' });
    expect(next.toString()).toBe('');
    const paged = updateFilters(new URLSearchParams('q=a'), { page: 2 });
    expect(paged.get('page')).toBe('2');
  });
  it('sends local-day boundaries as ISO timestamps and a default page size', () => {
    const params = toApiParams({ created_from: '2026-12-01', created_to: '2026-12-02' });
    expect(params.created_from).toBe(new Date('2026-12-01T00:00:00').toISOString());
    expect(params.created_to).toBe(new Date('2026-12-02T23:59:59.999').toISOString());
    expect(params.page_size).toBe('25');
  });
  it('builds the export URL from the same filters without pagination', () => {
    const url = new URL(exportPath({ status: 'NEEDS_REVIEW', q: 'acme', page: '2', page_size: '25' }), 'http://x');
    expect(url.pathname).toBe('/api/leads/export');
    expect(Object.fromEntries(url.searchParams)).toEqual({ status: 'NEEDS_REVIEW', q: 'acme' });
  });
});
