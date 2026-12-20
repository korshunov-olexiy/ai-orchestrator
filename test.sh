#!/bin/sh
set -eu
umask 077
SOURCE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
cd "$SOURCE"
for script in install.sh update.sh test.sh scripts/*.sh; do sh -n "$script"; done
python3 -B -c 'from pathlib import Path; [compile(p.read_bytes(),str(p),"exec") for folder in ("orchestrator","scripts","tests") for p in Path(folder).rglob("*.py")]'
PYTHONDONTWRITEBYTECODE=1 python3 -W error::ResourceWarning -m unittest discover -s tests -v
