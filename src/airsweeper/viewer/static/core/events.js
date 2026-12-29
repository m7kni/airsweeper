// One stream per page. Hints never replace a filtered query or a job's own reply.
const changes = new EventTarget();
let ready = false;
const versions = new Map();
export const version = (kind) => versions.get(kind) ?? 0;

const kinds = ["arrival", "job", "recording"];
function connection(up) {
  if (!up && !ready) return; // repeated errors must not postpone the fallback poll
  ready = up;
  // No replay on reconnect. Readers between waits must see the gap too.
  if (up) for (const kind of kinds) versions.set(kind, version(kind) + 1);
  changes.dispatchEvent(new Event("connection"));
}

function connect(delay = 2000) {
  const stream = new EventSource("/api/v1/events");
  stream.onerror = () => {
    connection(false);
    // CONNECTING belongs to the browser. Only replace a terminal stream.
    if (stream.readyState !== EventSource.CLOSED) return;
    stream.onerror = null;
    setTimeout(() => connect(Math.min(30_000, delay * 2)), delay + Math.random() * 500);
  };
  const alert = () => document.dispatchEvent(new Event("alerts-changed"));
  stream.addEventListener("ready", () => {
    delay = 2000;
    connection(true);
    alert();
  });
  stream.addEventListener("alert", alert);
  for (const kind of kinds) {
    stream.addEventListener(kind, () => {
      versions.set(kind, version(kind) + 1);
      changes.dispatchEvent(new Event(kind));
    });
  }
}

if (typeof EventSource !== "undefined") {
  connect();
  document.addEventListener("visibilitychange", () => { if (!document.hidden) connection(ready); });
}

/** Read on reconnect and on hints. Poll at the original rate only when disconnected.
 * A slow safety check catches a proxy buffering the stream or a change during a read. */
export function watchChanges(kind, read, fallback) {
  let timer;
  const schedule = () => {
    clearInterval(timer);
    timer = setInterval(read, ready ? Math.max(30_000, fallback * 4) : fallback);
  };
  const reconnect = () => { schedule(); if (ready) read(); };
  changes.addEventListener(kind, read);
  changes.addEventListener("connection", reconnect);
  schedule();
  return () => {
    clearInterval(timer);
    changes.removeEventListener(kind, read);
    changes.removeEventListener("connection", reconnect);
  };
}

export function nextChange(kind, signal, delay) {
  return new Promise((resolve) => {
    const done = () => { cancel(); signal.removeEventListener("abort", done); resolve(); };
    const cancel = watchChanges(kind, done, delay);
    signal.addEventListener("abort", done, { once: true });
    if (signal.aborted || delay <= 0) done();
  });
}
