#!/bin/sh
set -eu

# Change the URL and checksum together after verifying the upstream release signature.
url=https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz
sum=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433
name=${url##*/}
output=$1/$name
if [ -d "$output" ]; then
    printf 'FFmpeg output is a directory: %s\n' "$output" >&2
    exit 1
fi
tmp=$(mktemp "$output.XXXXXX")
trap 'rm -f -- "$tmp"' EXIT

# A connection reset is not covered by curl's default retry policy.
# Use a file so each retry discards any bytes from the failed transfer.
curl --disable --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 15 --max-time 75 --retry 3 --retry-all-errors --retry-max-time 120 \
    --output "$tmp" "$url"
printf '%s  %s\n' "$sum" "$tmp" | sha256sum -c >&2
mv -f -- "$tmp" "$output"
printf '%s\n' "$name"
