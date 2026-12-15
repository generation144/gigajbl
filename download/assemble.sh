#!/bin/sh
set -eu
cd -- "$(dirname -- "$0")"
file=VoiceAssistant-Ubuntu-x86_64.AppImage
cat VoiceAssistant.part-* > "$file"
sha256sum -c "$file.sha256"
chmod +x "$file"
