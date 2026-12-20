#!/bin/sh
# Invoke with sh install.sh (Android shared storage is noexec).
set -eu
umask 077
SOURCE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
command -v python3 >/dev/null 2>&1 || { echo 'Install Python: pkg install python'; exit 1; }
exec python3 -B "$SOURCE/scripts/deploy.py" "$@"
