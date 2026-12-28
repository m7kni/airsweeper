---
kind: guide
reader: operator
---

# Preview a SondeHub handoff

The SondeHub worker prepares checked weather balloon fixes from a private listen or harvest SQLite
store. It is off by default. It connects only to a receiver on numeric loopback, not to the public
SondeHub service. Nothing in the recorder, harvest or viewer starts it.

## Preview without sending

Choose a private settings file. The uploader callsign is a public label sent with every frame.
Do not use a host name, account name or label that identifies your location.

```toml
[sondehub]
enabled = true
uploader_callsign = "TEST-STATION"
```

With the package installed, run the worker as a Python module:

```sh
python -m airsweeper.sondehub_command --config sondehub.toml --database listen.db --dry-run
```

The preview reads only candidate telemetry from completed listen or harvest runs. It prints counts,
not the payload or paths, and does not open a socket or create delivery state. It does not check
what a receiver has already accepted. Omit `--dry-run` for the same behaviour.

## Send to a local receiver

Set `endpoint` under `[sondehub]` to your receiver's numeric loopback HTTP address, explicit port
and `/sondes/telemetry` path. The worker does not use proxies or follow redirects. Keep any receiver
that is only for testing disconnected from further relays.

```sh
install -d -m 700 sondehub-state
python -m airsweeper.sondehub_command --config sondehub.toml --database listen.db \
  --state sondehub-state/delivery.db --execute
```

The worker only hands off gzip batches of checked balloon telemetry. Receiver position is absent
unless you add `[sondehub.receiver]`, set `enabled = true` in that table and give it `latitude`,
`longitude` and `degrees`. Choose a grid width from 0.1 to 10 degrees. The worker rounds each
coordinate to the angular grid and does not send receiver altitude. Angular bins are not a fixed
distance on the ground. Leave this section off if you do not want to disclose even your coarse
position. Do not treat the omission as anonymity: the uploader label and balloon fixes are sent.

Keep the delivery file private and reuse it for the same receiver and uploader label. The file
records frame digests, including older acknowledgements, so a later pass can deliver a newly added
fix out of time order without replaying acknowledged fixes. Do not delete it to clear an error.
The worker does not change the listen database. Run again if it reports the per-run batch limit.

The local receiver must return HTTP 200 or 204 only when it has accepted the whole batch, and HTTP
429 only when it has accepted none. A failed connection before sending or a 429 can be retried.
If the receiver asks for a longer delay than the worker can wait, run again later. If the connection
breaks after a send starts or the receiver returns an unexpected status, the worker stops. It will
not replay that batch on restart: check the receiver's records before deciding how to reconcile
it. Do not discard the state or start a new one to replay an uncertain batch.
