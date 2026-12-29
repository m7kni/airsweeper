// Requests to the viewer's own server. Every failure is an ApiError with a plain sentence.
import { encode } from "./address.js";

const BASE = "/api/v1";
const LIMIT = 30_000;

export class ApiError extends Error {
  constructor({ code, message, retry, at, suggest }, status = 0) {
    super(message);
    Object.assign(this, { code, retry, status, at, suggest });
  }
}

async function request(path, options, signal, read = (reply) => reply.json()) {
  const limit = AbortSignal.timeout(LIMIT);
  try {
    const reply = await fetch(BASE + path, { ...options, signal: signal ? AbortSignal.any([signal, limit]) : limit });
    if (reply.ok) return await read(reply);
    const body = await reply.json();
    throw new ApiError(body.error, reply.status);
  } catch (error) {
    if (error instanceof ApiError || signal?.aborted) throw error;
    if (limit.aborted) {
      throw new ApiError({ code: "too_slow", message: "The viewer did not answer in time.", retry: true });
    }
    throw new ApiError({ code: "unreachable", message: "The viewer cannot be reached.", retry: true });
  }
}

/** get("/items", {kind: ["message"]}, signal). Filters have the same form as in a link. */
export function get(path, filters, signal) {
  const query = encode(filters).toString();
  return request(query ? `${path}?${query}` : path, {}, signal);
}

/** Check a download for a refusal before saving its bytes. */
export const download = (path, filters, signal) =>
  request(`${path}?${encode(filters)}`, {}, signal, (reply) => reply.blob());

/** A typed array and its geometry from the stored spectrum tile endpoint. */
export const getTile = (path, signal) => request(path, {}, signal, async (reply) => ({
  about: JSON.parse(reply.headers.get("signal")),
  bytes: new Uint8Array(await reply.arrayBuffer()),
}));

/** send("POST", "/tags", {name: "example"}) */
export const send = (method, path, body = {}) =>
  request(path, { method, headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
