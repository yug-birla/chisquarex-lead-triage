import { formatFullDateTime, formatTime } from '../lib/format.js';
import { CheckIcon, ClockIcon, CrossIcon, SkipIcon } from './Icons.jsx';

const ICONS = { completed: CheckIcon, failed: CrossIcon, pending: ClockIcon, skipped: SkipIcon };
const STATUS_TEXT = { completed: 'Completed', failed: 'Failed', pending: 'Pending', skipped: 'Skipped' };

/** Renders server-built timeline items in the order given (already chronological). */
export default function Timeline({ items }) {
  return (
    <ol className="timeline">
      {items.map((item, index) => {
        const Icon = ICONS[item.status] || ClockIcon;
        return (
          <li key={`${item.stage}-${index}`} className="timeline-item" data-status={item.status}>
            <span className="timeline-node">
              <Icon size={13} />
            </span>
            <div>
              <p className="timeline-title">
                {item.title}
                <span className="visually-hidden"> ({STATUS_TEXT[item.status]})</span>
              </p>
              {item.detail && <p className="timeline-detail">{item.detail}</p>}
              {item.model && (
                <p className="timeline-meta">
                  {item.provider} / {item.model}
                </p>
              )}
            </div>
            <time className="timeline-time" dateTime={item.at || undefined}
              title={item.at ? formatFullDateTime(item.at) : undefined}>
              {item.at ? formatTime(item.at) : 'Not yet'}
            </time>
          </li>
        );
      })}
    </ol>
  );
}
