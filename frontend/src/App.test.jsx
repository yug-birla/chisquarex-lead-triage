import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import App, { NAV_ITEMS } from './App.jsx';

function renderAt(path) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App />
    </MemoryRouter>,
  );
}

describe('App shell', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{"status":"ok"}', { status: 200 })));
  });
  afterEach(() => vi.unstubAllGlobals());

  it('renders the four PD-01 navigation areas', () => {
    renderAt('/');
    for (const item of NAV_ITEMS) {
      expect(screen.getByRole('link', { name: item.label })).toBeInTheDocument();
    }
  });

  it('lands directly on the dashboard overview without a login screen', () => {
    renderAt('/');
    expect(screen.getByRole('heading', { name: 'Overview' })).toBeInTheDocument();
    expect(screen.queryByText(/log ?in|sign ?in|sign ?up/i)).not.toBeInTheDocument();
  });

  it('redirects unknown routes to the overview', () => {
    renderAt('/does-not-exist');
    expect(screen.getByRole('heading', { name: 'Overview' })).toBeInTheDocument();
  });
});
