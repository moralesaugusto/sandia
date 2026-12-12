#!/bin/sh
# Rebuild src/sandia/static/app.css after adding Tailwind classes to templates.
# Downloads the pinned standalone Tailwind CLI (no Node.js) on first use.
set -eu
cd "$(dirname "$0")/.."
VERSION=3.4.17
case "$(uname -m)" in
  x86_64) ARCH=x64 SHA=7d24f7fa191d2193b78cd5f5a42a6093e14409521908529f42d80b11fde1f1d4 ;;
  aarch64 | arm64) ARCH=arm64 SHA=69b1378b8133192d7d2feb12a116fa12d035594f58db3eff215879e4ad8cf39b ;;
  *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac
BIN=.tailwind/tailwindcss-$VERSION-$ARCH
if [ ! -x "$BIN" ]; then
  mkdir -p .tailwind
  curl -sSfL -o "$BIN.part" "https://github.com/tailwindlabs/tailwindcss/releases/download/v$VERSION/tailwindcss-linux-$ARCH"
  echo "$SHA  $BIN.part" | sha256sum -c --quiet
  chmod +x "$BIN.part" && mv "$BIN.part" "$BIN"
fi
"$BIN" -c tailwind/tailwind.config.js -i tailwind/input.css -o src/sandia/static/app.css --minify
