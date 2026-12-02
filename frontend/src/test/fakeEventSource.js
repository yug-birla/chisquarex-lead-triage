// Minimal controllable EventSource for tests. Instances are recorded in FakeEventSource.instances.
export class FakeEventSource {
  static instances = [];

  static reset() {
    FakeEventSource.instances = [];
  }

  static last() {
    return FakeEventSource.instances[FakeEventSource.instances.length - 1];
  }

  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.listeners = {};
    this.closed = false;
    this.onopen = null;
    this.onerror = null;
    FakeEventSource.instances.push(this);
  }

  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }

  close() {
    this.readyState = 2;
    this.closed = true;
  }

  // ---- test controls
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }

  emit(type, id, data) {
    for (const fn of this.listeners[type] || []) {
      fn({ type, lastEventId: String(id), data: JSON.stringify(data) });
    }
  }

  /** Temporary network drop: the browser keeps retrying (readyState CONNECTING). */
  drop() {
    this.readyState = 0;
    this.onerror?.({});
  }

  /** Permanent failure (e.g. HTTP 429/503): the browser gives up (readyState CLOSED). */
  fail() {
    this.readyState = 2;
    this.onerror?.({});
  }
}

FakeEventSource.CONNECTING = 0;
FakeEventSource.OPEN = 1;
FakeEventSource.CLOSED = 2;
