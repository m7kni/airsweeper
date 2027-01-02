// Pure comparisons for the Packet diff view: header deltas, decoded fields, readings and bytes.
import { roleHeading, schemeName } from "./names.js";

function flatten(parts, prefix = "", out = []) {
  for (const part of Array.isArray(parts) ? parts : []) {
    if (!part || typeof part !== "object") continue;
    const path = prefix ? `${prefix}.${part.name}` : String(part.name ?? "");
    if (Array.isArray(part.parts)) flatten(part.parts, path, out);
    else out.push({ ...part, path });
  }
  return out;
}

function fieldsOf(found) {
  const map = new Map();
  for (const part of flatten(found?.fields || [])) map.set(part.path, part);
  const texts = Array.isArray(found?.texts) ? found.texts : [];
  texts.forEach((one, index) => {
    const key = texts.length === 1 ? "text" : `text.${one.part || index + 1}`;
    if (map.has(key)) return;
    map.set(key, {
      name: key,
      path: key,
      label: one.part ? `Text (${one.part})` : "Text",
      ...(one.hidden ? { hidden: one.hidden } : { value: one.text ?? undefined }),
    });
  });
  return map;
}

/** Extracted position parts are separate from `fields`, so compare them under a stable key. */
function positionsOf(found) {
  const map = new Map();
  for (const part of Array.isArray(found?.position) ? found.position : []) {
    if (!part || typeof part !== "object" || !part.name) continue;
    const key = `position.${part.name}`;
    map.set(key, { ...part, path: key, label: part.label || String(part.name) });
  }
  return map;
}

function addPositions(left, right, a, b) {
  for (const [key, part] of positionsOf(a)) left.set(key, part);
  for (const [key, part] of positionsOf(b)) right.set(key, part);
}

/** Extracted decoder check groups are separate from `fields`, so compare them under stable keys. */
function checksOf(found) {
  const map = new Map();
  const groups = found?.checks;
  if (!groups || typeof groups !== "object") return map;
  for (const group of Object.keys(groups).sort(textOrder)) {
    for (const part of flatten(groups[group], `checks.${group}`)) {
      if (!part.path) continue;
      map.set(part.path, { ...part, label: part.label || String(part.name ?? part.path) });
    }
  }
  return map;
}

function addChecks(left, right, a, b) {
  for (const [key, part] of checksOf(a)) left.set(key, part);
  for (const [key, part] of checksOf(b)) right.set(key, part);
}

/** The extracted frame type is not in `fields`, so compare it under a stable key. */
function addFrameType(left, right, a, b) {
  const key = "heard.frame_type";
  const part = (found) => {
    const one = heard(found, "frame_type");
    if (!one) return null;
    return { ...one, name: key, path: key, label: one.label || "Frame type" };
  };
  const one = part(a), two = part(b);
  if (one) left.set(key, one);
  if (two) right.set(key, two);
}

function readingsOf(found) {
  const map = new Map();
  for (const part of Array.isArray(found?.readings) ? found.readings : []) {
    if (!part || typeof part !== "object") continue;
    map.set(String(part.name ?? part.label ?? ""), part);
  }
  return map;
}

const textOrder = (a, b) => {
  const left = String(a ?? ""), right = String(b ?? "");
  return left < right ? -1 : left > right ? 1 : 0;
};

function identitiesOf(found) {
  const roles = new Map();
  for (const who of Array.isArray(found?.identities) ? found.identities : []) {
    if (!who || typeof who !== "object") continue;
    const role = String(who.role || "identity");
    if (!roles.has(role)) roles.set(role, []);
    roles.get(role).push(who);
  }
  for (const entries of roles.values()) {
    entries.sort((a, b) => textOrder(a.scheme, b.scheme)
      || textOrder(a.value, b.value) || textOrder(a.id, b.id));
  }
  return roles;
}

/** Decoded header identities are not in `fields`, so compare them by role as well. */
function addIdentities(left, right, a, b) {
  const leftRoles = identitiesOf(a), rightRoles = identitiesOf(b);
  const roles = [...new Set([...leftRoles.keys(), ...rightRoles.keys()])].sort(textOrder);
  for (const role of roles) {
    const one = leftRoles.get(role) || [], two = rightRoles.get(role) || [];
    const count = Math.max(one.length, two.length);
    for (let index = 0; index < count; index += 1) {
      const key = count === 1 ? `identity.${role}` : `identity.${role}.${index + 1}`;
      const part = (who) => {
        if (!who) return undefined;
        const scheme = String(who.scheme ?? "");
        const value = who.value ?? who.id ?? "";
        const label = roleHeading(role, scheme) + (count === 1 ? "" : ` ${index + 1}`);
        if (who.hidden) return { name: key, path: key, label, hidden: who.hidden };
        const system = scheme ? schemeName(scheme) : "";
        return {
          name: key,
          path: key,
          label,
          value,
          scheme,
          says: system ? `${value} on ${system}` : String(value),
        };
      };
      const leftPart = part(one[index]), rightPart = part(two[index]);
      if (leftPart) left.set(key, leftPart);
      if (rightPart) right.set(key, rightPart);
    }
  }
}

const sameValue = (a, b) => {
  if (a?.hidden || b?.hidden) return a?.hidden === b?.hidden;
  return JSON.stringify(a?.value) === JSON.stringify(b?.value)
    && (a?.unit || "") === (b?.unit || "")
    && (a?.scheme || "") === (b?.scheme || "")
    && (a?.says || "") === (b?.says || "");
};

function heard(found, name) {
  return (Array.isArray(found?.heard) ? found.heard : []).find((part) => part.name === name);
}

function source(found, name) {
  return (Array.isArray(found?.source) ? found.source : []).find((part) => part.name === name);
}

const number = (value) => (typeof value === "number" && Number.isFinite(value) ? value : null);
const parseNumber = (value) => {
  const n = Number(value);
  return value !== null && value !== undefined && Number.isFinite(n) ? n : null;
};

export function compareItems(a, b) {
  const timeA = Date.parse(heard(a, "t")?.value);
  const timeB = Date.parse(heard(b, "t")?.value);
  const freqA = parseNumber(heard(a, "freq_hz")?.value);
  const freqB = parseNumber(heard(b, "freq_hz")?.value);
  const snrA = parseNumber(heard(a, "snr_db")?.value);
  const snrB = parseNumber(heard(b, "snr_db")?.value);
  const left = fieldsOf(a), right = fieldsOf(b);
  addChecks(left, right, a, b);
  addFrameType(left, right, a, b);
  addIdentities(left, right, a, b);
  addPositions(left, right, a, b);
  const names = [...new Set([...left.keys(), ...right.keys()])].sort((x, y) => x.localeCompare(y));
  const fields = names.map((name) => {
    const one = left.get(name), two = right.get(name);
    const status = !one ? "added" : !two ? "removed" : sameValue(one, two) ? "same" : "changed";
    const valueA = number(one?.value), valueB = number(two?.value);
    return {
      name,
      label: two?.label || one?.label || name,
      a: one,
      b: two,
      status,
      delta: valueA !== null && valueB !== null ? valueB - valueA : null,
      unit: two?.unit || one?.unit || "",
    };
  });
  const leftReadings = readingsOf(a), rightReadings = readingsOf(b);
  const readingNames = [...new Set([...leftReadings.keys(), ...rightReadings.keys()])]
    .sort((x, y) => x.localeCompare(y));
  const measurements = readingNames.map((name) => {
    const one = leftReadings.get(name), two = rightReadings.get(name);
    const status = !one ? "added" : !two ? "removed" : sameValue(one, two) ? "same" : "changed";
    const valueA = number(one?.value), valueB = number(two?.value);
    return {
      name,
      label: two?.label || one?.label || name,
      a: one,
      b: two,
      status,
      delta: valueA !== null && valueB !== null ? valueB - valueA : null,
      unit: two?.unit || one?.unit || "",
    };
  });
  return {
    time: { a: timeA, b: timeB, deltaSeconds: Number.isFinite(timeA) && Number.isFinite(timeB) ? (timeB - timeA) / 1000 : null },
    frequency: { a: freqA, b: freqB, deltaHz: freqA !== null && freqB !== null ? freqB - freqA : null },
    snr: { a: snrA, b: snrB, deltaDb: snrA !== null && snrB !== null ? snrB - snrA : null },
    protocol: { a: a?.type || source(a, "type")?.value || "", b: b?.type || source(b, "type")?.value || "" },
    protection: { a: a?.encrypted ? "Encrypted" : "Clear", b: b?.encrypted ? "Encrypted" : "Clear" },
    fields,
    measurements,
  };
}

function bytesOf(hex) {
  const clean = String(hex ?? "").replace(/\s+/g, "").toLowerCase();
  if (!/^[0-9a-f]*$/.test(clean) || clean.length % 2) return null;
  return (clean.match(/../g) || []).map((pair) => parseInt(pair, 16));
}

const bitsInByte = (value) => {
  let count = 0;
  for (let bit = 0; bit < 8; bit++) if (value & (1 << bit)) count++;
  return count;
};

/** Align B against A with a byte shift. Positive shifts B to the right. */
export function hexDiff(aHex, bHex, shift = 0) {
  const a = bytesOf(aHex), b = bytesOf(bHex);
  if (a === null || b === null) return { bytes: [], differing: 0, xorBits: 0, invalid: true };
  // Beyond touching either frame, a shift only adds empty positions.
  const asked = Number.isInteger(shift) ? shift : 0;
  const at = Math.max(-b.length, Math.min(a.length, asked));
  const start = Math.min(0, at), end = Math.max(a.length, at + b.length);
  const bytes = [];
  let differing = 0, xorBits = 0;
  for (let offset = start; offset < end; offset++) {
    const left = offset >= 0 && offset < a.length ? a[offset] : null;
    const rightIndex = offset - at;
    const right = rightIndex >= 0 && rightIndex < b.length ? b[rightIndex] : null;
    const xor = left !== null && right !== null ? left ^ right : null;
    // An unmatched byte is an addition or removal, with no XOR to count.
    const differs = left !== right;
    if (differs) {
      differing++;
      if (xor !== null) xorBits += bitsInByte(xor);
    }
    bytes.push({ offset, a: left, b: right, xor, differs });
  }
  return { bytes, differing, xorBits, invalid: false };
}
