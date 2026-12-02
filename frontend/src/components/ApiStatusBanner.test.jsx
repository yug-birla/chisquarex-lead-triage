import { act, fireEvent, render, screen } from '@testing-library/react';
import ApiStatusBanner from './ApiStatusBanner.jsx';

const timing = { slowAfterMs: 100, retryEveryMs: 1000, wakeBudgetMs: 3500, attemptTimeoutMs: 50 };

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

async function advance(ms) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe('ApiStatusBanner (cold-start handling)', () => {
  it('shows nothing when the API answers immediately', async () => {
    const check = vi.fn().mockResolvedValue({ status: 'ok' });
    render(<ApiStatusBanner check={check} {...timing} />);
    await advance(0);
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('shows the waking banner while retrying, then clears when the API wakes', async () => {
    const check = vi
      .fn()
      .mockRejectedValueOnce(new Error('down'))
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValue({ status: 'ok' });
    render(<ApiStatusBanner check={check} {...timing} />);
    await advance(0);
    expect(screen.getByRole('status')).toHaveTextContent(/Waking up the API/);
    await advance(1000);
    expect(screen.getByRole('status')).toHaveTextContent(/attempt 2/);
    await advance(1000);
    expect(check).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('shows the waking banner when the first check is merely slow', async () => {
    let resolve;
    const check = vi.fn(() => new Promise((r) => (resolve = r)));
    render(<ApiStatusBanner check={check} {...timing} />);
    await advance(150);
    expect(screen.getByRole('status')).toBeInTheDocument();
    await act(async () => resolve({ status: 'ok' }));
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('gives up after the wake budget and offers a retry', async () => {
    const check = vi.fn().mockRejectedValue(new Error('down'));
    render(<ApiStatusBanner check={check} {...timing} />);
    await advance(5000);
    expect(screen.getByRole('alert')).toHaveTextContent(/not reachable/);
    const callsBefore = check.mock.calls.length;

    check.mockResolvedValue({ status: 'ok' });
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await advance(0);
    expect(check.mock.calls.length).toBe(callsBefore + 1);
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
