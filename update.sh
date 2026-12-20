#!/bin/sh
# Deploy local source changes, without touching the database, config or logs.
set -eu
umask 077
SOURCE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec sh "$SOURCE/install.sh" "$@"
