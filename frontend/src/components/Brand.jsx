import { AppLink } from '../lib/mode.jsx';

/** χ² mark: a lime tile with the chi-square symbol, drawn as text for crisp scaling. */
export function BrandMark({ size = 32 }) {
  return (
    <svg className="brand-mark" width={size} height={size} viewBox="0 0 32 32" aria-hidden="true">
      <path d="M4 1h24l3 3v24l-3 3H4l-3-3V4z" fill="#c6ff00" />
      <text x="15" y="22" textAnchor="middle" fontFamily="'Chakra Petch', sans-serif"
        fontWeight="700" fontSize="17" fill="#0b1000">χ</text>
      <text x="24" y="13" textAnchor="middle" fontFamily="'Chakra Petch', sans-serif"
        fontWeight="700" fontSize="9" fill="#0b1000">2</text>
    </svg>
  );
}

export default function Brand() {
  return (
    <AppLink to="/" className="brand" aria-label="ChiSquareX overview">
      <BrandMark />
      <span className="brand-name">
        ChiSquareX
        <span className="brand-sub">Lead intake and triage</span>
      </span>
    </AppLink>
  );
}
