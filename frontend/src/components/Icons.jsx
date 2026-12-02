// Minimal inline icon set (1.5px strokes). Decorative: hidden from assistive tech.
function Svg({ children, size = 18 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      {children}
    </svg>
  );
}

export const OverviewIcon = (p) => (
  <Svg {...p}><rect x="3" y="3" width="7" height="9" /><rect x="14" y="3" width="7" height="5" /><rect x="14" y="12" width="7" height="9" /><rect x="3" y="16" width="7" height="5" /></Svg>
);
export const LeadsIcon = (p) => (
  <Svg {...p}><path d="M4 6h16M4 12h16M4 18h10" /></Svg>
);
export const IntakeIcon = (p) => (
  <Svg {...p}><path d="M12 3v12M7 10l5 5 5-5M4 19h16" /></Svg>
);
export const SettingsIcon = (p) => (
  <Svg {...p}><circle cx="12" cy="12" r="3" /><path d="M12 2v3M12 19v3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M2 12h3M19 12h3M4.9 19.1 7 17M17 7l2.1-2.1" /></Svg>
);
export const SearchIcon = (p) => (
  <Svg {...p}><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></Svg>
);
export const DownloadIcon = (p) => (
  <Svg {...p}><path d="M12 4v11M7 10l5 5 5-5M5 20h14" /></Svg>
);
export const CheckIcon = (p) => (
  <Svg {...p}><path d="m5 12 5 5 9-10" /></Svg>
);
export const CrossIcon = (p) => (
  <Svg {...p}><path d="M6 6l12 12M18 6 6 18" /></Svg>
);
export const ClockIcon = (p) => (
  <Svg {...p}><circle cx="12" cy="12" r="8" /><path d="M12 8v4l3 2" /></Svg>
);
export const SkipIcon = (p) => (
  <Svg {...p}><path d="M6 12h12" /></Svg>
);
export const CopyIcon = (p) => (
  <Svg {...p}><rect x="9" y="9" width="11" height="11" rx="1" /><path d="M5 15V5a1 1 0 0 1 1-1h10" /></Svg>
);
export const BackIcon = (p) => (
  <Svg {...p}><path d="M15 6l-6 6 6 6" /></Svg>
);
