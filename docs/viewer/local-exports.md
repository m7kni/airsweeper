# Local exports

Starting the viewer sends no sensor snapshots. Use a private broker on a trusted network only. `airsweeper viewer mqtt` needs a literal local IP in `viewer.mqtt_host`. It sends one MQTT 3.1.1 snapshot with Home Assistant sensor discovery and state. The connection is anonymous and unencrypted, with no retained messages or delivery guarantee. Run the command on a timer and after Home Assistant restarts. The viewer's read connection needs access to the migrated viewer tables.

With no further settings the snapshot contains only the number of unread alerts, the number of recordings started in the past hour and the noise floor when those recordings have channel levels. The floor is the mean linear power across positive readings, converted to dBFS.

To include your sensors, put exact operator names in `viewer.mqtt_names` or tag names in `viewer.mqtt_tags`, for example `["ha-export"]`. A tag must be applied by hand to a reception with just one device. It allows that device, not just the tagged report. Avoid shared names. Matching is case sensitive. Remove the name or tag to stop new publications. This does not erase messages or entities already held elsewhere.

Only checked, readable measurements in the viewer's device summary qualify. After a recording changes, its readings stay out of the snapshot until the worker has checked the new load. A removed recording no longer contributes readings. The exporter recognises temperature in Celsius, relative humidity and pressure in hPa. It uses a local database number and measurement label for each entity, not the transmitted identifier, name or tag. A rebuilt database can assign different numbers.

## Public positions

Set `viewer.cot_host` to a literal local IP, set `viewer.cot_port` to the UDP port of your private TAK listener and explicitly set `viewer.cot_positions = true`. Run `airsweeper viewer cot selection.json` with a trusted viewer JSON export of up to 32 MiB. The command sends checked, unencrypted position frames from ADS-B, APRS and supported radiosondes only. It never sends a recording's receiver position, calls, message text or sender labels. Each event expires one minute after the reported fix, so a map may hide old events. UDP does not confirm receipt. No TAK service runs in the viewer.

## Offline reference snapshots

Run `airsweeper viewer migrate` first. With an edit connection, schedule these commands after your own offline copies have been updated. They read complete local files of up to 32 MiB. Nothing fetches reference data on startup or while browsing.

* `airsweeper viewer satnogs transmitters.json` reads a SatNOGS DB transmitter array with `uuid`, `description` and optional frequency limits, mode and NORAD catalogue number.
* `airsweeper viewer sondehub sites.json` reads a SondeHub launch site object keyed by station or an array of sites with unique names. Each site needs `station_name` or `name` and `position` in latitude, longitude order, or separate `latitude` and `longitude` fields.

Check the source and licence of your copy before import. Use only [SatNOGS DB](https://db.satnogs.org/) contributor data under [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) and [SondeHub](https://sondehub.org/) contributor data under [CC BY-SA 2.0](https://creativecommons.org/licenses/by-sa/2.0/). The viewer keeps selected fields, with credit and licence in each entry. Keep that attribution and share adaptations under the corresponding licence. No reference data is bundled.

Each successful import replaces only that source's snapshot. A valid subset also replaces the whole snapshot, so do not import a single page of results. Filter Catalogue by source to see the read-only entries. They do not identify received signals. Some type guide entries also link to SigIDWiki. Only opening the link visits that site.
