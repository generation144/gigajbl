#!/bin/bash
set -euo pipefail

baseline=$(realpath "$1")
overlay=$(realpath "$2")
output=$(realpath -m "$3")
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT

printf '%s  %s\n' a08e03aeb4f8d491dc940ae4ca5c514e4588d5646d2f22524ad82ba3c723dd11 "$baseline" | sha256sum -c
offset=$("$baseline" --appimage-offset)
unsquashfs -no-progress -processors 4 -o "$offset" -d "$temp/AppDir" "$baseline"
cp -a --remove-destination "$overlay/." "$temp/AppDir/"
chmod -R a+rX "$temp/AppDir"
mksquashfs "$temp/AppDir" "$temp/payload" -noappend -all-root -no-xattrs \
  -comp zstd -Xcompression-level 8 -b 256K -processors 4 -no-progress -all-time 0 -mkfs-time 0
head -c "$offset" "$baseline" > "$output"
cat "$temp/payload" >> "$output"
chmod 755 "$output"
