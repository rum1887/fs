#!/usr/bin/env bash
# Build fs.app (the notifier) into <fs home>/data. macOS only; needs the Xcode command line tools (swiftc).
set -euo pipefail
cd "$(dirname "$0")"
OUT="${1:-../data/fs.app}"
rm -rf "$OUT" && mkdir -p "$OUT/Contents/MacOS"
cp Info.plist "$OUT/Contents/Info.plist"
swiftc -O main.swift -o "$OUT/Contents/MacOS/fs-notify" -framework UserNotifications -framework AppKit
codesign --force --sign - "$OUT" >/dev/null 2>&1   # ad-hoc signature: enough for local notifications
echo "built $OUT"
