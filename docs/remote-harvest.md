---
description: Send one authorised recording to an isolated worker through object storage and check the returned result at home.
kind: guide
reader: operator
---

# Run a remote harvest worker

Use object storage to give a worker one recording from a fixed [shared harvest](shared-harvest.md) plan. Only the home machine talks to PostgreSQL. Start with invented data.

!!! warning "Choose a trusted worker"
    Encryption protects the transfer, not the worker. The worker sees the samples, paths and decoded results. Only send recordings you have [permission to share](law-and-privacy.md). Machine time, storage and transfers can cost money. The deadline stops the worker command, not the rented machine or its billing.

## Prepare both ends

At home, check and seed the plan. Reserve a node name for the relay. Do not run a cluster supervisor under that name. Keep its settings, database login and original recordings at home. Choose `lease_seconds` long enough to upload, work and collect. The relay does not renew the lease.

Use the same trusted image, pinned by digest, at both ends. The relay compares the configured digests. It cannot check which image the host actually ran. Run as a normal user. Give the worker access only to the object store, not your network, database or home file shares. Give it an empty writable directory at the **same absolute path** as the recording directory in the plan. The loader uses the original path to identify the recording.

Use a Linux worker with `/proc` mounted for its own process namespace. The deadline guard must be able to adopt orphaned readers and read `/proc/thread-self/children`. If either check fails, it refuses to start the job.

Set numerical thread limits in the worker environment before starting `work`. For a single numerical thread set `OPENBLAS_NUM_THREADS=1` and `OMP_NUM_THREADS=1`, as in the shared deployment. The guard passes the numerical settings recorded in the result manifest and `PATH` to the worker. It does not forward database or storage credentials. OpenTelemetry stays disabled, but the worker still sends encrypted progress to object storage.

Run these checks inside each environment. The image normally starts `airsweeper`, so select `python` as the entry point for module commands. You need OpenSSL 3 or later on the command path, the readers in the plan and FFmpeg for audio. Only the home installation needs the search extra.

```sh
openssl version
python -m airsweeper.harvest.remote --help
```

In a new private directory on **each** machine, create a fresh key and certificate for this attempt. These keys have no passphrase. Keep them outside the recordings and spool.

```sh
umask 077
openssl req -x509 -newkey rsa:3072 -noenc -keyout identity.pem -out recipient.pem -days 1 -subj /CN=temporary
```

Exchange only the public `recipient.pem` files over a trusted channel. Save the other end's certificate as `peer.pem`. Never put the keys or settings in object storage or logs.

## Budget and authorise the transfer

Make a private `home.json` like this. Replace the paths and digest. Set `deadline` to an integer Unix time in seconds, in the future but less than one lease away. Use a different absolute spool path for every attempt. The spool must be accessible only to its owner.

```json
{
  "settings": "/config/node.json",
  "spool": "/work/sending",
  "image": "sha256:<64 lowercase hex digits>",
  "identity": "/config/identity.pem",
  "recipient": "/config/peer.pem",
  "deadline": 0,
  "objects": {}
}
```

```sh
python -m airsweeper.harvest.remote estimate home.json
```

This does not claim work. The estimates cover the whole plan, exclude encryption overhead and allow the larger of 32 MiB or the input size for each result. `input_parts` gives the part count for each recording in plan order. A send claims one eligible recording, not necessarily the first. Allow enough parts for the largest candidate.

Use your storage provider's signing tool at home to issue short-lived HTTPS URLs for a fresh object prefix. Put them in `objects` by object name and HTTP method, for example `{"input": {"PUT": "<signed URL>"}}`. For Azure block blobs also set `azure` to `true` at both ends. Keep the URLs private. Do not give the worker a storage account key or permission to list the bucket.

| Object | Home | Worker |
| --- | --- | --- |
| `input` and `input-0`, `input-1`, etc. | PUT | GET |
| `output` and `output-0`, `output-1`, etc. | GET | PUT |
| `progress` | GET | PUT |

Include separate HEAD and DELETE URLs at home for every reserved object. Parts start at zero in each direction. Each file takes at least one part if non-empty. Round up separately per file in units of 32 MiB. Results can include many small files. Reserve spare output names. The worker overwrites `progress` with its latest encrypted phase.

## Send and collect

Resume the queue when ready. In the home environment run:

```sh
airsweeper cluster /config/node.json resume --all
python -m airsweeper.harvest.remote send home.json
```

Resuming also lets any other active nodes claim work. Pass the printed `pin` to the worker through a trusted channel separate from the store. Make `worker.json` independently. Use the worker's own key, the home's public certificate, its own private spool, the same `image` and a `deadline` no later than the home's. Include only the worker URLs in `objects`. Set `pin` to the printed value and `recordings` to the empty directory. **Omit `settings`.**

Start the command explicitly on the worker:

```sh
python -m airsweeper.harvest.remote work worker.json
```

After `sealed` is true, return home:

```sh
python -m airsweeper.harvest.remote collect home.json
airsweeper cluster /config/node.json load
airsweeper cluster /config/node.json status
python -m airsweeper.harvest.remote list home.json
```

Check the accepted ordinal and the loaded count. Follow the [usual loading steps](shared-harvest.md#read-the-results) when the plan finishes.

## Retry or remove objects

If a command fails, check the deadline, certificate pair, pin, available space and URL permissions. Renew expired URLs for the **same objects** and add more numbered output URLs at both ends if needed. Repeat the failed command with the same spool, keys and unchanged input. Completed parts and sealed work can be reused. If the worker is lost or the data is damaged, let the lease expire and claim again with a fresh spool, keys and prefix. A replacement claim fences out late results.

`list` checks only the configured names. Keep the complete home configuration until you have checked the load. To remove those objects, run the following **only when you no longer need them**:

```sh
python -m airsweeper.harvest.remote remove home.json
python -m airsweeper.harvest.remote list home.json
```

An empty listing means none of the configured objects is visible. Check the provider's version retention policy separately. Removal does not erase local plaintext, spools or keys. Dispose of the worker's storage securely and stop the machine yourself.
