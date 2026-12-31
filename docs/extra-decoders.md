---
kind: guide
reader: operator
---

# Extra decoder programs

Keep trusted Linux programs outside the image. Only the one-off installer needs a writable mount. Give each reader, worker and viewer the same folder read-only. Programs run with the service's permissions, so keep other users from writing to it.

## Install with Docker

Run as an ordinary user. Make the folder searchable by the image user (10001). Check the terms for your use, including the linked components. Do not proceed if you lack permission.

```sh
mkdir -m 755 decoders
image=ghcr.io/m7kni/airsweeper:main
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD/decoders:/decoders" "$image" decoder-programs fetch ardopcf
docker run --rm -v "$PWD/decoders:/decoders:ro" "$image" decoder-programs list
```

Look for `ardopcf (listen-ardop): extra, extra: ready`. Use `fetch all` for all available downloads. It names manual builds separately. For unattended use, add `--accept-terms` instead of answering the prompt and omit `-it`. This accepts the listed terms for every download. No service downloads programs on startup.

## Install with Compose

In the same directory as your Compose file, make `decoders` as above. Add this service under `services` and copy its read-only mount to each consumer:

```yaml
services:
  decoder-tools:
    image: ghcr.io/m7kni/airsweeper:main
    profiles: [tools]
    volumes:
      - ./decoders:/decoders:ro
```

Override that mount for the installer only:

```sh
docker compose run --rm --user "$(id -u):$(id -g)" -v "$PWD/decoders:/decoders:rw" decoder-tools decoder-programs fetch ardopcf
docker compose run --rm decoder-tools decoder-programs list
```

## Supply an SDRplay kit offline

Use your own trusted, unpacked Linux API kit for the image processor. Read the vendor licence first. Only proceed if it allows this local copy and use. You do not need to install anything on the host. `fetch all` never includes this kit.

Put these files under `kit` beside the `decoders` folder:

- `bin/sdrplay_apiService`
- `include/sdrplay_api.h` and the other `.h` files it needs in `include`
- `lib/libsdrplay_api.so` and its versioned files in `lib`

Use real directories and files. Library links can point to another file name in the same directory. The installer copies their contents as regular files. It refuses an existing `decoders/sdrplay` folder, even if empty.

With the image already available locally, mount the kit read-only and allow writes to the destination for this one command:

```sh
image=ghcr.io/m7kni/airsweeper:main
docker run --rm -it --network none --user "$(id -u):$(id -g)" \
  -v "$PWD/kit:/kit:ro" -v "$PWD/decoders:/decoders" \
  "$image" decoder-programs fetch sdrplay --kit /kit
docker run --rm --network none -v "$PWD/decoders:/decoders:ro" "$image" decoder-programs list
```

Answer the prompt or add `--accept-terms` for unattended copying. `installed` means the files and processor passed inspection. It does not confirm library dependencies, API compatibility or a working receiver. For `invalid`, check the file layout and permissions. For `wrong_processor`, use the Linux kit for the architecture printed by `list`.

Keep `/decoders` read-only on the receiving service. To start the vendor service, you must separately set `AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE=1` on that service. Leave it unset for the installer and file checks.

## Copy by hand

Use a clean folder. For a verified [publisher release](https://github.com/pflarue/ardop/releases/tag/1.0.4.1.3), choose `ardopcf_amd64_Linux_64` for x86_64 or `ardopcf_arm_Linux_64` for aarch64. Compare `sha256sum` with the checksum printed by `fetch ardopcf` before agreeing. For example:

```sh
install -m 755 ardopcf_amd64_Linux_64 decoders/ardopcf
```

For a distribution, use `decoders/NAME/bin/NAME`, with its own data and libraries beside `bin`. Set the executable's run path to `$ORIGIN/../lib`, not a service-wide library path. An adjacent `NAME.version` can record the exact version you checked. Without it the version is unknown. A receipt is not a signature.

### Build DSD-neo for local use

The publisher's Linux AppImages are not a verified command-line build at the required revision. Check the [component terms](https://github.com/arancormonk/dsd-neo/blob/56d5405c2af950d1ed4210a639c648fbb45b15b5/COPYRIGHT), including non-commercial restrictions, before building. On a clean Debian trixie system matching the image processor, install `git`, `build-essential`, `cmake`, `pkg-config`, `libssl-dev` and `libsndfile1-dev`. Start beside `decoders`:

```sh
set -eu
prefix="$PWD/decoders/dsd-neo"
rev=56d5405c2af950d1ed4210a639c648fbb45b15b5
git clone https://github.com/arancormonk/mbelib-neo.git
git -C mbelib-neo checkout --detach 4fd42bd0fe379c4cbef8ab7b5a8b6a06c5e11385
cmake -S mbelib-neo -B mbe-build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_LIBDIR=lib
cmake --build mbe-build
cmake --install mbe-build --prefix "$prefix"
git clone https://github.com/arancormonk/dsd-neo.git
git -C dsd-neo checkout --detach "$rev"
cmake -S dsd-neo -B dsd-build -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
  -DDSD_AUDIO_BACKEND=none -DDSD_ENABLE_TERMINAL_UI=OFF \
  -DCMAKE_PREFIX_PATH="$prefix" -DCMAKE_INSTALL_RPATH='$ORIGIN/../lib'
cmake --build dsd-build
cmake --install dsd-build --prefix "$prefix"
printf '%s\n' "$rev" > "$prefix/bin/dsd-neo.version"
```

Check with `decoder-programs list` in the image, not on the build machine. For `missing_library`, supply matching dependencies in the program's `lib` folder, including any dependencies those libraries need. `ardopcf` needs `libasound.so.2` in the image. A ready result checks file layout and direct libraries, not decoding.

## After an image update

Keep the folder and run the read-only check again with the new image. Follow the action for each program. The installer checks the checksum before writing and never upgrades an existing copy. Move an incompatible copy aside before installing a replacement. An included copy wins unless you set the override shown by `list`, for example `AIRSWEEPER_PREFER_RTL_433=1`. Recreate the service after changing its mounts or environment.
