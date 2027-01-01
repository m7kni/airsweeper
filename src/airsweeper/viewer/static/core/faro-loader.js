// Classic scripts: the upstream IIFEs share the SDK global. Only load fixed local paths.
function script(bundle) {
  return new Promise((resolve, reject) => {
    const tag = document.createElement("script");
    tag.src = `/vendor/faro-${bundle}.iife.js`;
    tag.onload = resolve;
    tag.onerror = reject;
    document.head.append(tag);
  });
}

// Keep timing and status, not resource names, referrers or element descriptions.
function timings(values) {
  return Object.fromEntries(Object.entries(values || {}).filter(([, value]) =>
    Number.isFinite(value) || (typeof value === "string" && /^-?\d+(\.\d+)?$/.test(value))));
}

function traces(payload) {
  // OTLP embeds addresses in resource, scope, span, event and error attributes.
  return { resourceSpans: payload.resourceSpans.map(({ scopeSpans }) => ({
    resource: { attributes: [] },
    scopeSpans: scopeSpans.map(({ spans }) => ({
      spans: spans.map(({ traceId, spanId, parentSpanId, kind, startTimeUnixNano, endTimeUnixNano, status }) => ({
        traceId, spanId, parentSpanId, kind, startTimeUnixNano, endTimeUnixNano,
        name: "viewer request", status: { code: status?.code },
      })),
    })),
  })) };
}

function filter(app, screens) {
  const route = (name) => screens.includes(name) ? name : "not-found";
  return ({ type, payload, meta }) => {
    const { timestamp, name, attributes } = payload;
    const safe = { type, meta: {
      app, view: { name: route(meta.view?.name) },
      // Faro's next hook enforces sampling and removes this internal flag.
      session: { id: meta.session?.id, attributes: { isSampled: meta.session?.attributes?.isSampled } },
    } };
    // Build a new payload for each supported kind. Never forward arbitrary messages,
    // contexts, stack traces, DOM selectors, user actions or added SDK fields.
    switch (type) {
      case "exception":
        safe.payload = { timestamp, type: "Error", value: "Viewer error" };
        break;
      case "log":
        if (payload.level !== "error") return null;
        safe.payload = { timestamp, level: "error", message: "Viewer console error" };
        break;
      case "measurement":
        if (payload.type !== "web-vitals") return null;
        safe.payload = { timestamp, type: payload.type, values: timings(payload.values) };
        break;
      case "trace":
        safe.payload = traces(payload);
        break;
      case "event": {
        let fields;
        if (name === "view_changed") {
          fields = { fromView: route(attributes.fromView), toView: route(attributes.toView) };
        } else if (["session_start", "session_resume", "session_extend"].includes(name)) {
          fields = {};
        } else if (["faro.performance.resource", "faro.performance.navigation"].includes(name)) {
          fields = timings(attributes);
        } else if (name.startsWith("faro.session_recording.")) {
          // Replay's own beforeSend runs before serialisation.
          const { recording_id, seq, gen, event } = attributes;
          fields = { recording_id, seq, gen, event };
        } else return null;
        safe.payload = { timestamp, name, attributes: fields };
        break;
      }
      default: return null;
    }
    return safe;
  };
}

// rrweb's text mask does not cover links, data attributes, titles or CSS.
function replayFilter(masked) {
  function clean(node) {
    if (node.attributes) node.attributes = {};
    if (node.isStyle || masked && node.textContent) node.textContent = "******";
    node.childNodes?.forEach(clean);
  }
  return (event) => {
    const { data, type } = event;
    if (type === 4) data.href = "about:blank";
    else if (type === 2) clean(data.node);
    else if (type === 3) {
      if (data.source === 0) {
        data.attributes = [];
        data.adds.forEach(({ node }) => clean(node));
        if (masked) data.texts.forEach((text) => { text.value = "******"; });
      } else if (data.source === 5) {
        if (masked) data.text = "******";
      } else if (![1, 2, 3, 4, 6].includes(data.source)) return null;
    } else if (![0, 1].includes(type)) return null;
    return event;
  };
}

export async function load({ url, app, tracing, replay, sessionTracking }, screens) {
  await script("web-sdk");
  const sdk = window.GrafanaFaroWebSdk;
  const instrumentations = sdk.getWebInstrumentations({ trackNavigation: false });
  if (tracing) {
    await script("web-tracing");
    instrumentations.push(new window.GrafanaFaroWebTracing.TracingInstrumentation({ instrumentationOptions: tracing }));
  }
  if (replay) {
    await script("instrumentation-replay");
    instrumentations.push(new window.GrafanaFaroInstrumentationReplay.ReplayInstrumentation({
      ...replay,
      // The header may include ordinary typing; catalogue controls can opt out in either mode.
      blockSelector: "head, body > :not(#top, #side, #bottom), input:not(#topq[type=search]), textarea, select, [contenteditable], [data-replay-exclude]",
      ignoreSelector: "input:not(#topq[type=search]), textarea, select, [data-replay-exclude]",
      beforeSend: replayFilter(replay.maskAllInputs),
    }));
  }
  return sdk.initializeFaro({ url, app, sessionTracking, instrumentations,
    consoleInstrumentation: { consoleErrorAsLog: true },
    beforeSend: filter(app, screens), batching: { enabled: true, sendTimeout: 500 },
  });
}
