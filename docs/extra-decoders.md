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

In the same directory as your Compose file, make `decoders` as above. Add these two tools under `services`. Give each reader, worker and viewer the same read-only mount as `decoder-tools`. Only `decoder-install` can write to the folder.

```yaml
services:
  decoder-install:
    image: ghcr.io/m7kni/airsweeper:main
    profiles: [tools]
    volumes:
      - ./decoders:/decoders:rw
  decoder-tools:
    image: ghcr.io/m7kni/airsweeper:main
    profiles: [tools]
    volumes:
      - ./decoders:/decoders:ro
```

Run the installer as the folder owner. Then check the result as the image user:

```sh
docker compose run --rm --user "$(id -u):$(id -g)" decoder-install decoder-programs fetch ardopcf
docker compose run --rm decoder-tools decoder-programs list
```

## Add the SDRplay API

Read the [SDRplay API licence](https://sdrplay.com/hardware-api/) effective 12 January 2021 before proceeding. It covers SDRplay radios only and gives no clear right to redistribute the kit. Keep it out of shared images. Section 6 allows device details to be sent to SDRplay without notice. Keep the receiving container offline by default.

Use the `decoders` directory above. Obtain the original `SDRplay_RSP_API-Linux-3.15.2.run` from the official SDRplay site and place it beside `decoders`. Install with networking disabled and the kit file mounted read-only. Answer the separate licence prompt, or add `--accept-terms` if you have accepted the licence and need an unattended install. `fetch all` excludes this kit.

```sh
image=ghcr.io/m7kni/airsweeper:main
docker run --rm -it --network none --user "$(id -u):$(id -g)" \
  -v "$PWD/SDRplay_RSP_API-Linux-3.15.2.run:/vendor.run:ro" -v "$PWD/decoders:/decoders" \
  "$image" decoder-programs fetch sdrplay --input /vendor.run
```

If you want the installer container to download the kit from SDRplay instead, omit `--network none`, the `/vendor.run` mount and `--input /vendor.run`. This uses the network for installation only. Both paths check the entire file against the same pinned SHA-256 before reading its archive. Neither executes the installer or installs anything on the host. The command puts the service in `sdrplay/bin`, ten headers in `sdrplay/include`, the library and relative links in `sdrplay/lib` and the licence in `sdrplay/sdrplay_license.txt`. It never replaces an existing `sdrplay` folder. If the checksum fails, check the vendor version rather than unpacking it yourself.

Check the files without starting the service:

```sh
docker run --rm --network none -v "$PWD/decoders:/decoders:ro" "$image" decoder-programs list
```

`installed` checks files and processor, not dependencies, API compatibility or a receiver. For `invalid` or `wrong_processor`, move the old kit aside and repeat the installation in the target image. The vendor tests Linux on Ubuntu LTS through 24.04. See the [RSPduo hardware checks](radios.md#hackrf-one-and-rspduo-hardware-checks) for what the read-only Compose setup verified.

Only on a receiving container, separately set `AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE=1` to start the vendor service. For example, after authorising a radio probe on Linux, set `device` to the USB device node for that radio. Check that its group has read and write access, then run:

```sh
docker run --rm --network none --device "${device:?set the SDRplay USB device path}" \
  --group-add "$(stat -c %g "$device")" -e AIRSWEEPER_SDRPLAY_ACCEPT_LICENSE=1 \
  -v "$PWD/decoders:/decoders:ro" "$image" doctor
```

Use the current device node for each probe. For a recorder that needs USB access after reconnecting, see the [bus mount and device rule](getting-started.md#keep-usb-access-after-reconnecting).

## Copy by hand

Use a clean folder. For a verified [publisher release](https://github.com/pflarue/ardop/releases/tag/1.0.4.1.3), choose `ardopcf_amd64_Linux_64` for x86_64 or `ardopcf_arm_Linux_64` for aarch64. Compare `sha256sum` with the checksum printed by `fetch ardopcf` before agreeing. For example:

```sh
install -m 755 ardopcf_amd64_Linux_64 decoders/ardopcf
```

For a distribution, use `decoders/NAME/bin/NAME`, with its own data and libraries beside `bin`. Set the executable's run path to `$ORIGIN/../lib`, not a service-wide library path. An adjacent `NAME.version` can record the exact version you checked. Without it the version is unknown. A receipt is not a signature.

### Choose a sensor decoder

A ready `decoders/rtl_433` takes priority over the image's copy without an environment setting. Different builds can give different sensor results. To keep using the image's copy, move any extra `rtl_433` and its receipt out of the mounted folder before upgrading.

To use your own trusted Linux build, run `install -m 755 rtl_433 decoders/rtl_433`. Check `decoder-programs list --json` for `source` and `version`. The check never runs the extra program. Its version is unknown unless you supply `decoders/rtl_433.version`.

If the extra is absent or fails the file checks, `source` shows `installed`. The bundled build at `c7b4bc9a` reports `25.12`. For the full revision and the checksums for both architectures, see `/usr/share/doc/airsweeper/decoder-manifest.json` in the image.

### Build DSD-neo for local use

The publisher's Linux AppImages are not a verified command-line build at the required revision. Check the [component terms](https://github.com/arancormonk/dsd-neo/blob/56d5405c2af950d1ed4210a639c648fbb45b15b5/COPYRIGHT), including non-commercial restrictions, before building. Use a clean Debian 13 (trixie) build environment matching the image processor (amd64 or arm64). Install `git`, `build-essential`, `cmake`, `pkg-config`, `libssl-dev`, `libsndfile1-dev` and `patchelf` there. Start beside `decoders` as an ordinary user. The build needs a new `dsd-neo` folder. If you already have one, keep it and build in a separate workspace.

```sh
set -eu
umask 022
prefix="$PWD/decoders/dsd-neo"
mkdir "$prefix"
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

In the same shell, copy the audio libraries from Debian's directory for your processor. The program's `RUNPATH` finds `libsndfile.so.1`, but it does not help that library find `libFLAC.so.14`. Give each copy its own run path. Keep the single quotes so `$ORIGIN` means the directory containing that library. Leave the system files unchanged.

```sh
syslib="/usr/lib/$(dpkg-architecture -qDEB_HOST_MULTIARCH)"
for name in libsndfile.so.1 libFLAC.so.14 libvorbis.so.0 libvorbisenc.so.2 \
            libogg.so.0 libopus.so.0 libmpg123.so.0 libmp3lame.so.0; do
  copy="$prefix/lib/$name"
  test ! -e "$copy" && test ! -L "$copy" || exit 1
  install -m 644 "$syslib/$name" "$copy"
  patchelf --set-rpath '$ORIGIN' "$copy"
done
```

Check in the image, not on the build machine, which already has the audio libraries:

```sh
docker run --rm --network none -v "$PWD/decoders:/decoders:ro" \
  ghcr.io/m7kni/airsweeper:main decoder-programs list
```

Look for `dsd-neo (listen-ysf): extra, extra: ready`. For `missing_library`, check that all eight files are readable and `patchelf --print-rpath` on each copy prints `$ORIGIN`. A ready result checks the layout and library dependencies of the program and its private libraries, not binary compatibility or decoding. `ardopcf` needs `libasound.so.2` in the image.

## After an image update

Keep the folder and run the read-only check again with the new image. Follow the action for each program. The installer checks the checksum before writing and never upgrades an existing copy. Move an incompatible copy aside before installing a replacement. For programs other than `rtl_433`, an included copy wins unless you set the override shown by `list`, for example `AIRSWEEPER_PREFER_FFMPEG=1`. Recreate the service after changing its mounts or environment.
