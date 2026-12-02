#!/usr/bin/env bash
set -euo pipefail
root=$(mktemp -d "$RUNNER_TEMP/brew-fever.XXXXXXXX")
trap 'rm -rf -- "$root"' EXIT
mkdir -p evidence
node -e 'if (!globalThis.WebSocket) process.exit(1)'
if ! command -v xvfb-run >/dev/null; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq xvfb xauth
fi
curl --fail --location --silent --show-error --max-time 90 --output "$root/Fluent.AppImage" \
  https://github.com/yang991178/fluent-reader/releases/download/v1.3.2/Fluent.Reader.1.3.2.AppImage
printf '%s  %s\n' 555bd609f4131f5f99e89207eaf65ee93683916acade50320835783f7db4eb4a "$root/Fluent.AppImage" | sha256sum -c -
chmod u+x "$root/Fluent.AppImage"
(cd "$root" && ./Fluent.AppImage --appimage-extract >/dev/null)
printf '%s\n' 'Starting release-pinned Ubuntu Fever lab with native article shortcuts and sanitized transport checks.'
xvfb-run -a -s '-screen 0 1440x900x24' python3 sync-fever/lab.py "$root" "$root/squashfs-root/AppRun" evidence
