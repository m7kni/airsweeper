# Local exports

Starting the viewer sends no sensor snapshots. Use a private broker on a trusted network only. `airsweeper viewer mqtt` needs a literal local IP in `viewer.mqtt_host`. It sends one MQTT 3.1.1 snapshot with Home Assistant sensor discovery and state. The connection is anonymous and unencrypted, with no retained messages or delivery guarantee. Run the command on a timer and after Home Assistant restarts. The viewer's read connection needs access to the migrated viewer tables.

With no further settings the snapshot contains only the number of unread alerts, the number of recordings started in the past hour and the noise floor when those recordings have channel levels. The floor is the mean linear power across positive readings, converted to dBFS.

To include your sensors, put exact operator names in `viewer.mqtt_names` or tag names in `viewer.mqtt_tags`, for example `["ha-export"]`. A tag must be applied by hand to a reception with just one device. It allows that device, not just the tagged report. Avoid shared names. Matching is case sensitive. Remove the name or tag to stop new publications. This does not erase messages or entities already held elsewhere.

Only checked, readable measurements in the viewer's device summary qualify. The exporter recognises temperature in Celsius, relative humidity and pressure in hPa. It uses a local database number and measurement label for each entity, not the transmitted identifier, name or tag. A rebuilt database can assign different numbers.
