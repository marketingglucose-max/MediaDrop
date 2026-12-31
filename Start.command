#!/bin/bash
set -e
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 керек: https://www.python.org/downloads/macos/"
  read -r -p "Enter басыңыз… "
  exit 1
fi
python3 -c 'import sys; assert sys.version_info >= (3,9), "Python 3.9+ needed"'
if [ ! -x bin/yt-dlp ] && ! command -v yt-dlp >/dev/null 2>&1 && [ ! -x /opt/homebrew/bin/yt-dlp ] && [ ! -x /usr/local/bin/yt-dlp ]; then
  echo "Алғашқы іске қосу: ресми yt-dlp модулі керек."
  read -r -p "Қазір орнату керек пе? [y/N] " answer
  case "$answer" in y|Y) /bin/bash Setup.command ;; esac
fi
echo "MediaDrop ашылып жатыр. Бағдарламаны тоқтату үшін осы терезеде Ctrl+C басыңыз."
exec python3 app.py
