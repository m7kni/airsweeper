// Only the viewer supplies URLs. No TileJSON, sprites, glyphs or links from the archive.
let sequence = 0;

function layers({ fills, roads, main }, green) {
  function layer(id, name, colour, width, filter) {
    const type = width ? "line" : "fill";
    const paint = width ? { "line-color": colour, "line-width": width } : { "fill-color": colour };
    return { id, source: "local", "source-layer": name, type, paint, ...(filter && { filter }) };
  }
  return [
    layer("land", "earth", fills.earth),
    layer("urban", "landuse", fills.urban, 0, ["in", "kind", "residential", "industrial"]),
    layer("green", "landuse", fills.green, 0, ["in", "kind", ...green]),
    layer("water", "water", fills.water, 0, ["==", "$type", "Polygon"]),
    layer("rivers", "water", fills.water, 2, ["==", "$type", "LineString"]),
    layer("buildings", "buildings", fills.buildings),
    layer("roads", "roads", roads, 1),
    layer("main", "roads", main, 2, ["in", "kind", "highway", "major_road"]),
  ];
}

/** Follow the grid's Mercator camera without a second set of input handlers. */
export async function renderer(canvas, archive, green, signal, redraw, fallback) {
  const gl = await import("../../vendor/maplibre-gl.mjs");
  if (signal.aborted) return;
  const scheme = `localmap${++sequence}`;
  const host = document.createElement("div");
  host.className = "map-vector";
  host.setAttribute("aria-hidden", "true");
  canvas.after(host);
  gl.addProtocol(scheme, async ({ url }) => {
    const [z, x, y] = url.split("://")[1].split("/").map(Number);
    const tile = await archive.read(z, x, y);
    // MapLibre transfers the buffer to its worker. Do not detach the label reader's copy.
    return { data: tile ? tile.data.slice(0) : new ArrayBuffer(0) };
  });
  let map, previous;
  function remove() {
    map?.remove();
    host.remove();
    gl.removeProtocol(scheme);
  }
  signal.addEventListener("abort", remove, { once: true });
  function stop() {
    signal.removeEventListener("abort", remove);
    remove();
    fallback();
  }
  return (left, top, world, width, height, palette) => {
    const centre = [(width / 2 - left) / world * 360 - 180,
      Math.atan(Math.sinh(Math.PI * (1 - (height - 2 * top) / world))) * 180 / Math.PI];
    const camera = { center: centre, zoom: Math.log2(world / 512) };
    if (!map) {
      try {
        map = new gl.Map({
          container: host, ...camera, interactive: false, attributionControl: false, trackResize: false,
          canvasContextAttributes: { preserveDrawingBuffer: true },
          minZoom: -2, maxZoom: 20, fadeDuration: 0,
          style: { version: 8, transition: { duration: 0, delay: 0 }, sources: {
            local: { type: "vector", tiles: [`${scheme}://{z}/{x}/{y}`], maxzoom: archive.maxZoom },
          }, layers: layers(palette, green) },
        });
      } catch {
        stop(); // Browsers without WebGL still get the local canvas renderer.
        return;
      }
      previous = palette;
      map.once("webglcontextlost", stop);
      map.once("load", redraw);
    }
    if (previous !== palette && !map.isStyleLoaded()) map.once("idle", redraw);
    else if (previous !== palette) {
      for (const { id, type, paint } of layers(palette, green)) {
        map.setPaintProperty(id, `${type}-color`, paint[`${type}-color`]);
      }
      previous = palette;
    }
    map.resize();
    map.jumpTo(camera);
  };
}
