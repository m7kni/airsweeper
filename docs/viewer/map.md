---
kind: guide
reader: user
---

# Reported positions

In Search, choose **Has: Position** or type `has:position`. Add any time range or other search filter you need, then choose **Map** above the results. Map and List keep those filters. Choose **Open in Search** to change them.

The viewer plots checked reports over a local OpenStreetMap extract. Drag to pan and turn the wheel to zoom at the pointer. With the map in focus, use the arrow keys and `+` or `-`. The keys and zoom buttons keep a selected or visible point in place. **Fit points** brings all the points on this page back into view.

You can use the grid while the local map loads. It stays visible where the file has no tiles. If the file is missing or the viewer cannot open it, a note beside **Fit points** tells you why. Switching theme recolours the map without moving the points. The map never contacts another site or marks the receiver. To add a background, [make a Protomaps extract](deploy.md#offline-map), put it beside `viewer.toml` as `map.pmtiles`, and set `map_file = "map.pmtiles"` under `[viewer]`.

A chevron points along the reported course. Hover or focus a point for its height, speed and course. **Colour by** changes the points and trails from station colours to a scale from blue (low) to red (high). Grey means unknown. Zoom in for finer trails, or choose a station for all its steps. Press **I** to isolate the focused or hovered station or return to all stations, **T** for trails, **L** for station labels and **H** to fit the points.

Drag **Replay time** to show only reports up to a moment on this page. Copy the address to reopen that moment with the same search filters. **Play** advances one report time per second at normal speed, skipping empty intervals. Choose a faster speed or jump to a day with reports. The day picker uses UTC. Moving to the end clears replay.

A number on the map counts nearby reports. Choose it to see the reports, newest first, then choose one to open its packet. Press Escape to close the list. Zooming in separates nearby points. Reports at exactly the same place stay together.

A report does not prove who sent it. Reports without one recorded sender never join a trail. Choose a station to fit its points on this page and step through them from oldest to newest. The viewer reads up to five batches of 200 reports. A trail joins reports only in the same batch and does not bridge a gap longer than six hours. Use **Earlier positions** to reach reports beyond the current page.

## Reception and terrain

Dashed boxes show the reported accuracy or the size of an APRS position cell where it is large enough to see. No box does not mean an exact position. **Reception density** darkens overlapping fixes. It shows where reports came from, not a prediction of coverage.

Under **Reception and terrain**, open a local GeoJSON file of up to 1 MiB. Use a line or polygon for a terrain horizon, or a feature collection with several outlines. A point with a `receiver` property matching the receiver name supplies its location. The file stays in this view, not on the server. Enable **Receiver links** and hover over or focus a single report to see the link and the signal to noise ratio (SNR) where recorded. The line connects the two ends. It does not establish a direct radio path. The viewer rounds the receiver to a tenth of a degree by default. Turn off receiver links before sharing a screenshot if that is still too close.

## Downloads

Choose **GeoJSON**, **KML** or **GPX** below the map. The file includes all reports on this page up to the replay time for the selected stations, including those outside the visible area. It contains the reported positions and times, not the receiver, terrain, message text or station names. Keep the file private. If a report is no longer available, reload the page before downloading.

Open a point to see its packet. In **List**, choose a column heading to sort the page and open the packet from its time. A handset location is a position report, not a registration, status frame or text without a position. Missing height, speed and course are shown as **unknown**.
