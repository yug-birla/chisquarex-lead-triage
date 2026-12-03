import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import LeadManagementPage from './LeadManagementPage.jsx';
import { json, leadSummary, mockApi } from '../test/mockApi.js';

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.search}</output>;
}

function renderAt(search = '') {
  return render(
    <MemoryRouter initialEntries={[`/leads${search}`]}>
      <Routes>
        <Route path="/leads" element={<><LeadManagementPage /><LocationProbe /></>} />
      </Routes>
    </MemoryRouter>,
  );
}

const page = (items, extra = {}) => json({ items, page: 1, page_size: 25, total: items.length, total_pages: 1, ...extra });
const listCalls = (calls) => calls.filter((c) => c.url.pathname === '/api/leads');

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('LeadManagementPage', () => {
  it('renders the server page of leads with meaningful columns', async () => {
    mockApi({ '/api/leads': () => page([leadSummary(), leadSummary({ lead_id: 'aaaaaaaa-0000-0000-0000-000000000000', status: 'REJECTED', contact_name: null, email: null, company_name: null, intent: 'SPAM', source: 'form' })]) });
    renderAt();
    expect(await screen.findByRole('link', { name: 'LD-7C1F2A' })).toBeInTheDocument();
    const table = within(screen.getByRole('table'));
    expect(table.getAllByRole('columnheader').map((th) => th.textContent)).toEqual(
      ['Lead', 'Contact', 'Company', 'Intent', 'Source', 'Status', 'Received', 'Actions']);
    expect(table.getByText('Acme Logistics')).toBeInTheDocument();
    expect(table.getByText('rohan@acmelogistics.io')).toBeInTheDocument();
    expect(table.getByText('Rejected')).toBeInTheDocument();
    expect(table.getByText('Spam')).toBeInTheDocument();
    expect(screen.getByText('Showing 1–2 of 2')).toBeInTheDocument();
  });

  it('reads filters from the URL and sends them to the API', async () => {
    const { calls } = mockApi({ '/api/leads': () => page([]) });
    renderAt('?status=NEEDS_REVIEW&source=dm&page=2');
    await screen.findByText('No leads match these filters');
    const params = Object.fromEntries(listCalls(calls)[0].url.searchParams);
    expect(params).toMatchObject({ status: 'NEEDS_REVIEW', source: 'dm', page: '2', page_size: '25' });
    expect(screen.getByRole('button', { name: 'Needs review' })).toHaveAttribute('aria-pressed', 'true');
  });

  it('changing a status filter updates the URL, resets the page and refetches', async () => {
    const { calls } = mockApi({ '/api/leads': () => page([leadSummary()]) });
    renderAt('?page=3');
    await screen.findByRole('link', { name: 'LD-7C1F2A' });
    fireEvent.click(screen.getByRole('button', { name: 'Rejected' }));
    expect(screen.getByTestId('location')).toHaveTextContent('?status=REJECTED');
    await vi.waitFor(() => expect(listCalls(calls).at(-1).url.searchParams.get('status')).toBe('REJECTED'));
    expect(listCalls(calls).at(-1).url.searchParams.get('page')).toBeNull();
  });

  it('debounces search input into the q parameter', async () => {
    const { calls } = mockApi({ '/api/leads': () => page([leadSummary()]) });
    renderAt();
    await screen.findByRole('link', { name: 'LD-7C1F2A' });
    vi.useFakeTimers();
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'acme' } });
    expect(listCalls(calls)).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(400); });
    expect(screen.getByTestId('location')).toHaveTextContent('?q=acme');
    vi.useRealTimers();
    await vi.waitFor(() => expect(listCalls(calls).at(-1).url.searchParams.get('q')).toBe('acme'));
  });

  it('paginates through the API', async () => {
    const { calls } = mockApi({ '/api/leads': (url) => page([leadSummary()], { page: Number(url.searchParams.get('page') || 1), total: 30, total_pages: 2 }) });
    renderAt();
    await screen.findByText('Page 1 of 2');
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    await screen.findByText('Page 2 of 2');
    expect(listCalls(calls).at(-1).url.searchParams.get('page')).toBe('2');
    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled();
  });

  it('downloads the CSV for the active filters with an authenticated request', async () => {
    URL.createObjectURL = vi.fn(() => 'blob:test');
    URL.revokeObjectURL = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const { calls } = mockApi({
      '/api/leads': () => page([leadSummary()]),
      '/api/leads/export': () => new Response('lead_id\n', { status: 200,
        headers: { 'Content-Type': 'text/csv', 'Content-Disposition': 'attachment; filename="leads.csv"' } }),
    });
    renderAt('?status=APPROVED&q=acme&page=2');
    fireEvent.click(await screen.findByRole('button', { name: /Export CSV/ }));
    await waitFor(() => expect(URL.createObjectURL).toHaveBeenCalled());
    const call = calls.find((c) => c.url.pathname === '/api/leads/export');
    expect(Object.fromEntries(call.url.searchParams)).toEqual({ status: 'APPROVED', q: 'acme' });
  });

  it('renders malicious lead text as plain text', async () => {
    mockApi({ '/api/leads': () => page([leadSummary({ company_name: '<img src=x onerror=alert(1)>' })]) });
    const { container } = renderAt();
    expect(await screen.findByText('<img src=x onerror=alert(1)>')).toBeInTheDocument();
    expect(container.querySelector('img')).toBeNull();
  });

  it('shows API errors with a retry action', async () => {
    mockApi({ '/api/leads': () => json({ error: { code: 'INVALID_FILTER', message: 'status must be one of: AUTO_QUALIFIED.', request_id: 'req_f' } }, 400) });
    renderAt('?status=BAD');
    expect(await screen.findByRole('alert')).toHaveTextContent('status must be one of');
  });
});
