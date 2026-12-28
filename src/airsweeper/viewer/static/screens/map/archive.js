// PMTiles v3 keeps its header and root directory in the first 16 KiB.
const url = "/api/v1/map.pmtiles";
const prefix = 16384;

/** Only read ranges from the viewer. Never follow a redirect or fetch an entire extract. */
export async function localArchive(signal) {
  async function range(offset, length, etag) {
    const response = await fetch(url, {
      mode: "same-origin", redirect: "error", cache: "no-store", signal,
      headers: { Range: `bytes=${offset}-${offset + length - 1}` },
    });
    if (response.status === 204 && offset === 0) return null;
    const tag = response.headers.get("etag");
    if (response.status !== 206 || (etag && tag !== etag)) {
      await response.body?.cancel();
      throw new Error("Local map range unavailable or archive changed");
    }
    return { data: await response.arrayBuffer(), etag: tag };
  }

  // No extract installed: keep the grid and skip loading the vector and compression readers.
  const first = await range(0, prefix);
  if (!first) return null;
  const { PMTiles, PbfReader, VectorTile } = await import("../../vendor/map.js");
  const archive = new PMTiles({
    getKey: () => url,
    getBytes: async (offset, length, _signal, etag) =>
      offset === 0 && length === prefix ? first : range(offset, length, etag),
  });
  const header = await archive.getHeader();
  if (header.tileType !== 1) throw new Error("Expected local vector tiles");
  return {
    maxZoom: header.maxZoom,
    async layers(z, x, y) {
      const tile = await archive.getZxy(z, x, y, signal);
      return tile && new VectorTile(new PbfReader(tile.data)).layers;
    },
  };
}
