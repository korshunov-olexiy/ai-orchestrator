#!/bin/sh
# Stage reviewed paths explicitly before packaging.
set -eu
umask 077
[ "$#" -eq 2 ] || { echo 'Usage: sh scripts/release.sh VERSION PREVIOUS_VERSION' >&2; exit 2; }
ver=$1
prev=$2
case "$ver" in *[!0-9a-z.-]*|'') exit 2;; esac
if git ls-files --error-unmatch MANIFEST.json >/dev/null 2>&1; then
    echo 'MANIFEST.json is generated; remove it from the Git index before packaging.' >&2
    exit 2
fi
test "$(python3 -B -m orchestrator --version)" = "$ver"
case "$prev" in *[!0-9a-z.-]*|'') exit 2;; esac
git diff --exit-code
git diff --check
git diff --cached --check
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
dest=${RELEASE_DIR:-$HOME}
out="$dest/ai-orchestrator-$ver.zip"
test ! -e "$out"
tree=$(git write-tree)
git ls-tree -r --name-only -z "$tree" >"$tmp/names"
git archive --prefix=frozen/ "$tree" >"$tmp/source.tar"
tar -xf "$tmp/source.tar" -C "$tmp"
test "$(cd "$tmp/frozen" && python3 -E -B -m orchestrator --version)" = "$ver"
echo "tree $tree"
python3 -E - "$tmp" "$ver" <<'PY'
import hashlib,json,re,sys,zipfile,os
from pathlib import Path
d=Path(sys.argv[1]); names=sorted(set((d/'names').read_bytes().decode().split('\0'))-{''})
rx=re.compile(rb'-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|(?:gh[pousr]_|github_pat_|sk-[a-zA-Z])[A-Za-z0-9_-]{20,}|(?:AIza|AKIA)[A-Za-z0-9_-]{16,}|(?i:Bearer\s+[a-z0-9_.-]{24,}|(?:secret|token|password|api.key)[\x22\x27]?\s*[:=]\s*[\x22\x27][A-Za-z0-9_-]{20,})')
os.chdir(d/"frozen")
# Local convenience launchers may already be tracked and contain private session IDs.
private_launchers={'run_agy.sh','run_codex.sh'}
screenshots={'docs/images/tui-narrow.png','docs/images/tui-wide.png'}
names=[n for n in names if n not in private_launchers]
files={}
with zipfile.ZipFile(d/'archive','x',compression=zipfile.ZIP_DEFLATED) as z:
 for n in names:
  p=Path(n)
  assert not p.is_symlink() and (n in ('.gitignore','LICENSE','config.example.json') or p.suffix in ('.md','.py','.sh') or n.startswith('docs/licenses/') or n in screenshots),n
  assert not any(x in ('.git','__pycache__','state-v6','logs','backups','sessions','graphify-out') for x in p.parts)
  assert not any(parent.is_symlink() for parent in p.parents)
  data=p.read_bytes()
  if n in screenshots:
   assert data.startswith(b'\x89PNG\r\n\x1a\n') and len(data)<2_000_000,n
  if p.suffix=='.py':compile(data,n,'exec')
  assert not rx.search(data),n
  files[n]=hashlib.sha256(data).hexdigest()
  z.writestr('ai-orchestrator/'+n,data)
 h=hashlib.sha256()
 for p in [Path('config.example.json'),*sorted(Path('orchestrator').rglob('*.py'))]:
  n=p.as_posix(); h.update(n.encode()+b'\0'+bytes.fromhex(files[n]))
 z.writestr('ai-orchestrator/MANIFEST.json',json.dumps({'version':sys.argv[2],'build':h.hexdigest(),'files':files},indent=2))
with zipfile.ZipFile(d/'archive') as z:
 assert not z.testzip()
 assert not any(Path(n).name in private_launchers for n in z.namelist())
 assert json.loads(z.read("ai-orchestrator/MANIFEST.json"))["files"]==files
 z.extractall(d)
 for n,h in files.items():assert hashlib.sha256((d/'ai-orchestrator'/n).read_bytes()).hexdigest()==h
print('manifest',len(files))
PY
# Use a reviewed local commit, never execute an older ZIP from shared storage.
ref=$(git rev-parse --verify --end-of-options "${PREVIOUS_REF:-HEAD}^{commit}")
git archive --prefix=ai-orchestrator/ "$ref" >"$tmp/base.tar"
mkdir "$tmp/previous"
tar -xf "$tmp/base.tar" -C "$tmp/previous"
unset GIT_CONFIG_COUNT GIT_INDEX_FILE AI_ORCHESTRATOR_HOME
deploy() { sh "$1/install.sh" --home "$tmp/$2" --bin-dir "$tmp/bin$2" >/dev/null; }
check() { test "$("$tmp/bin$1/ai-agent" --version)" = "$2"; }
python3 -B "$tmp/ai-orchestrator/scripts/deploy.py" --verify-only
sh "$tmp/ai-orchestrator/install.sh" --require-manifest --home "$tmp/fresh" --bin-dir "$tmp/binfresh" >/dev/null
sh "$tmp/ai-orchestrator/install.sh" --require-manifest --home "$tmp/fresh" --bin-dir "$tmp/binfresh" >/dev/null
check fresh "$ver"
deploy "$tmp/previous/ai-orchestrator" old
check old "$prev"
sh "$tmp/ai-orchestrator/install.sh" --require-manifest --home "$tmp/old" --bin-dir "$tmp/binold" >/dev/null
check old "$ver"
sh "$tmp/ai-orchestrator/update.sh" --rollback --home "$tmp/old" --bin-dir "$tmp/binold" >/dev/null
check old "$prev"
python3 -E - "$tmp" <<'PY'
import sqlite3,sys,pathlib
for p in pathlib.Path(sys.argv[1]).glob('*/state-*/runtime.db'):
 db=sqlite3.connect(p)
 assert db.execute('pragma integrity_check').fetchone()[0]=='ok' and not db.execute('pragma foreign_key_check').fetchall()
 print('SQLite OK',p.parent.name)
 db.close()
PY
python3 - "$tmp/archive" "$out" <<'END'
import shutil,sys
with open(sys.argv[1],'rb') as src,open(sys.argv[2],'xb') as dest:
 shutil.copyfileobj(src,dest)
END
cmp "$tmp/archive" "$out"
wc -c "$out"
sha256sum "$out"
