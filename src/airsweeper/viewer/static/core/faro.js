// No SDK imports here. The shell passes a lazy, local loader, never a script URL from settings.
// The loader owns Faro's beforeSend filter and replay masking. Never pass these viewer options
// straight to initializeFaro: they describe policy, not SDK configuration.
function collector(value) {
  if (typeof value !== "string" || !/^https?:\/\/[^/?]/i.test(value)) return null;
  if (/[\s\\#]/.test(value)) return null;
  try {
    const url = new URL(value);
    if (url.username || url.password) return null;
    return url.href;
  } catch {
    return null;
  }
}

const rate = (n) => Number.isFinite(n) && n >= 0 && n <= 1;

function policy(settings, version) {
  const url = collector(settings?.url);
  if (!url) return null;
  const { name = "airsweeper", environment, samplingRate = 1, replaySamplingRate = 1 } = settings;
  if (!rate(samplingRate) || samplingRate === 0) return null;
  if (settings.replay === true && !rate(replaySamplingRate)) return null;
  const replay = settings.replay === true && replaySamplingRate > 0;
  const masked = settings.fullText !== true;
  return {
    url,
    app: { name, environment, version },
    sessionTracking: { samplingRate },
    // An empty CORS list allows trace headers only on same-origin requests.
    tracing: settings.tracing === true ? { propagateTraceHeaderCorsUrls: [] } : false,
    replay: replay ? {
      samplingRate: replaySamplingRate,
      maskTextSelector: masked ? "*" : null,
      maskAllInputs: masked,
      maskInputOptions: { password: true },
    } : false,
  };
}

/**
 * Start once per page. load(policy) must return a promise of a Faro instance with api.setView.
 * Call the returned function from the router's changed(address) callback, including on first load.
 * Navigation never waits for the SDK. Keep only the latest known screen while it loads.
 */
export function startFaro(settings, { version, screens, load }) {
  const options = policy(settings, version);
  if (!options) return () => {};
  let api;
  let name;
  function publish() {
    if (!api || !name) return;
    try {
      api.setView({ name });
    } catch {
      // Stop reporting rather than breaking navigation or logging to the broken SDK.
      api = null;
    }
  }
  Promise.resolve().then(() => load(options)).then((faro) => {
    api = faro.api;
    publish();
  }).catch(() => { /* Optional telemetry is unavailable. */ });

  return ({ screen }) => {
    const next = screens.includes(screen) ? screen : "not-found";
    if (next === name) return;
    name = next;
    publish();
  };
}
