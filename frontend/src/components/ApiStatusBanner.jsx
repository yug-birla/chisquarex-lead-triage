import { useApiStatus } from '../lib/useApiStatus.js';

export default function ApiStatusBanner(props) {
  const { status, attempt, retry } = useApiStatus(props);

  if (status === 'online' || status === 'checking') return null;

  if (status === 'waking') {
    return (
      <div className="banner banner-info" role="status">
        Waking up the API (free-tier hosting sleeps when idle; this can take up to about 60
        seconds)… attempt {attempt}
      </div>
    );
  }

  return (
    <div className="banner banner-error" role="alert">
      The API is not reachable right now.{' '}
      <button type="button" onClick={retry}>
        Try again
      </button>
    </div>
  );
}
