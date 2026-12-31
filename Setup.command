#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p bin
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
# First-party release only; verify downloaded binary against its release checksum.
base="https://github.com/yt-dlp/yt-dlp/releases/latest/download"
echo "Ресми yt-dlp модулін жүктеу…"
curl --fail --location --show-error --silent --retry 2 "$base/yt-dlp_macos" -o "$tmp/yt-dlp_macos"
curl --fail --location --show-error --silent --retry 2 "$base/SHA2-256SUMS" -o "$tmp/SHA2-256SUMS"
(cd "$tmp"; grep -E '[[:space:]]\*?yt-dlp_macos$' SHA2-256SUMS > checksum; /usr/bin/shasum -a 256 -c checksum)
install -m 755 "$tmp/yt-dlp_macos" bin/yt-dlp
bin/yt-dlp --version
echo "Жүктеу модулі дайын."
BREW="$(command -v brew || true)"
if [ -z "$BREW" ] && [ -x /opt/homebrew/bin/brew ]; then BREW=/opt/homebrew/bin/brew; fi
if [ -z "$BREW" ] && [ -x /usr/local/bin/brew ]; then BREW=/usr/local/bin/brew; fi
if [ -n "$BREW" ]; then
  read -r -p "FFmpeg және Deno қосымша компоненттерін Homebrew көмегімен орнату керек пе? [y/N] " answer
  case "$answer" in y|Y) "$BREW" install ffmpeg deno;; esac
else
  echo "FFmpeg жоқ болса, дайын видео+аудио форматтары қолданылады."
  echo "Жоғары сапа/YouTube үшін Homebrew (brew.sh) арқылы: brew install ffmpeg deno"
fi
echo "Дайын! Start.command арқылы бағдарламаны іске қосыңыз."
