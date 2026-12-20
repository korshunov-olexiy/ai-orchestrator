#!/usr/bin/env python3
"""Copy only known source paths to private, versioned runtime; retain state."""
import argparse
import ast
import re
import datetime
import json
import hashlib
import time
import os
import shutil
import sys
import subprocess
import tempfile
from pathlib import Path

SOURCE=Path(__file__).resolve().parent.parent

def digest(folder):
    h=hashlib.sha256()
    for file in sorted(folder.rglob('*')):
        if file.is_file() and '__pycache__' not in file.parts:
            h.update(str(file.relative_to(folder)).encode()+b'\0')
            h.update(hashlib.sha256(file.read_bytes()).digest())
    return h.digest()


def source_version(source):
    """Read a literal version without executing the package under verification."""
    tree=ast.parse((source/'orchestrator/__init__.py').read_text(encoding='utf-8'))
    for node in tree.body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='__version__' for t in node.targets):
            version=ast.literal_eval(node.value)
            if isinstance(version,str): return version
    raise ValueError('Missing literal __version__')


def verify_source(source=None, require_manifest=False):
    source=(SOURCE if source is None else Path(source)).resolve()
    manifest=source/'MANIFEST.json'
    if manifest.is_symlink(): raise SystemExit('MANIFEST.json не може бути symlink')
    if not manifest.exists():
        if require_manifest: raise SystemExit('Відсутній MANIFEST.json: потрібен повний релізний ZIP')
        return False
    try:
        def unique_pairs(pairs):
            result={}
            for key,value in pairs:
                if key in result: raise ValueError('Duplicate manifest key')
                result[key]=value
            return result
        data=json.loads(manifest.read_text(encoding='utf-8'),object_pairs_hook=unique_pairs)
        expected=data['files']
        if not isinstance(expected,dict) or not expected: raise ValueError('Empty file inventory')
        required={'.gitignore','orchestrator/__init__.py','orchestrator/cli.py','config.example.json','install.sh','update.sh','scripts/deploy.py','README.md','LICENSE'}
        if not required.issubset(expected): raise ValueError('Incomplete file inventory')
        for name,sha in expected.items():
            path=source/name
            if (not isinstance(sha,str) or not re.fullmatch(r'[0-9a-f]{64}',sha)
                    or not name or '\\' in name or Path(name).is_absolute()
                    or Path(name).as_posix()!=name or '..' in Path(name).parts
                    or name=='MANIFEST.json' or not path.resolve().is_relative_to(source)
                    or any(p.is_symlink() for p in (path,*path.parents) if p!=source and p.is_relative_to(source))
                    or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=sha):
                raise SystemExit('Пошкоджено файл релізу '+name+'\nДля власного Git-каталогу видаліть застарілий згенерований MANIFEST.json; для ZIP — відновіть оригінальний пакет.')
        if data.get('version')!=source_version(source): raise ValueError('Manifest version mismatch')
        if 'build' in data:
            h=hashlib.sha256()
            for path in [source/'config.example.json',*sorted((source/'orchestrator').rglob('*.py'))]:
                name=path.relative_to(source).as_posix()
                h.update(name.encode()+b'\0'+bytes.fromhex(expected[name]))
            if data['build']!=h.hexdigest(): raise ValueError('Manifest BUILD mismatch')
        for folder in ('orchestrator','docs','scripts','tests'):
            for path in (source/folder).rglob('*'):
                if path.is_symlink() or (path.is_file() and '__pycache__' not in path.parts
                        and str(path.relative_to(source)) not in expected):
                    raise SystemExit('Сторонній файл у пакеті: '+str(path.relative_to(source)))
        # All installed top-level documents must be covered too.
        for path in source.glob('*.md'):
            if path.is_symlink() or path.name not in expected:
                raise SystemExit('Сторонній файл у пакеті: '+path.name)
    except (OSError,ValueError,TypeError,KeyError,AttributeError,SyntaxError) as exc:
        raise SystemExit('Некоректний MANIFEST.json: '+str(exc)) from None
    return True


def main():
    p=argparse.ArgumentParser(); p.add_argument('--home',type=Path,default=Path(os.environ.get('AI_ORCHESTRATOR_HOME',str(Path.home()/'.local/share/ai-orchestrator')))); p.add_argument('--bin-dir',type=Path,default=Path.home()/'.local/bin'); p.add_argument('--rollback',action='store_true'); p.add_argument('--require-manifest',action='store_true',help='Require an intact release manifest'); p.add_argument('--verify-only',action='store_true',help='Check source without installing'); args=p.parse_args()
    os.umask(0o077)
    home=args.home.expanduser().resolve(); bindir=args.bin_dir.expanduser().resolve()
    if args.rollback and (args.verify_only or args.require_manifest): p.error('Rollback does not verify source files')
    if not args.rollback:
        verified=verify_source(require_manifest=args.require_manifest or args.verify_only)
        if args.verify_only:
            print('MANIFEST: OK')
            return
        if not verified: print('Git/source mode: release manifest absent (trusted local source only)')
    if bindir.parts[1:2] in (('storage',),('sdcard',),('mnt',)): raise SystemExit('Launcher має бути приватним')
    if home.parts[1:2] in (('storage',),('sdcard',),('mnt',)): raise SystemExit('Runtime має бути приватним')
    if home==SOURCE or SOURCE in home.parents: raise SystemExit('Runtime must be outside source tree')
    if sys.version_info<(3,10): raise SystemExit('Python 3.10+ required')
    for d in (home,home/'releases',bindir): d.mkdir(parents=True,exist_ok=True,mode=0o700)
    for path in (home/'config.json',home/'state-v6',home/'releases',home/'backups',home/'run.lock',bindir/'ai-agent'):
        if path.is_symlink(): raise SystemExit('Приватне сховище не може бути symlink')
    import fcntl
    with (home/'run.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise SystemExit('Stop the active orchestrator before updating')
        old=(home/'current').resolve() if (home/'current').is_symlink() else None
        if old and old.parent!=home/'releases': raise SystemExit('Сторонній current')
        def activate(name,target):
            link=home/('.'+name+'-new')
            if link.is_symlink(): link.unlink()
            link.symlink_to(target.relative_to(home),target_is_directory=True)
            os.replace(link,home/name)
        def check(target):
            if target.parent!=home/'releases' or not (target/'orchestrator/cli.py').is_file():
                raise RuntimeError('Реліз недоступний')
            with tempfile.TemporaryDirectory(dir=home) as folder:
                temp=Path(folder)
                if (home/'config.json').exists(): shutil.copyfile(home/'config.json',temp/'config.json')
                env=dict(os.environ,AI_ORCHESTRATOR_HOME=folder,PYTHONDONTWRITEBYTECODE='1')
                env.pop('PYTHONPATH',None)
                subprocess.run([sys.executable,'-m','orchestrator','status'],cwd=target,env=env,check=True,timeout=20)
        config_path=home/'config.json'
        if args.rollback:
            previous=(home/'previous').resolve(strict=True)
            check(previous)
            activate('current',previous)
            if old: activate('previous',old)
            print('Відновлено',previous)
            return
        release=Path(tempfile.mkdtemp(prefix=datetime.datetime.now().strftime('%Y%m%d-%H%M%S-'),dir=home/'releases'))
        try:
            shutil.copytree(SOURCE/'orchestrator',release/'orchestrator',ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
            for name in ('config.example.json','README.md','LICENSE'):
                shutil.copy2(SOURCE/name,release/name)
            shutil.copytree(SOURCE/'docs',release/'docs')
            check(release)
            env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(home),PYTHONDONTWRITEBYTECODE='1')
            env.pop('PYTHONPATH',None)
            subprocess.run([sys.executable,'-m','orchestrator','status','--json'],
                           env=env,cwd=release,check=True,timeout=20,stdout=subprocess.DEVNULL)
            if old and (bindir/'ai-agent').is_file() and digest(old)==digest(release):
                shutil.rmtree(release)
                print('Поточний реліз уже встановлено')
                return
            if config_path.exists():
                backups=home/'backups'
                backups.mkdir(exist_ok=True,mode=0o700)
                with (backups/f'config-{time.time_ns()}.json').open('xb') as f:
                    f.write(config_path.read_bytes())
            else:
                fd,config_tmp=tempfile.mkstemp(dir=home)
                with os.fdopen(fd,'wb') as config: config.write((SOURCE/'config.example.json').read_bytes())
                os.replace(config_tmp,config_path)
            (home/'config.json').chmod(0o600)
            launcher=bindir/'ai-agent'
            # Native Python interpreter path, no reliance on /bin/sh or executable sdcard files.
            content=f'#!{sys.executable}\nimport os, sys\nfrom pathlib import Path\nroot = Path(os.environ.get("AI_ORCHESTRATOR_HOME", {str(home)!r})).expanduser().resolve()\nsys.path.insert(0, str((root / "current").resolve()))\nos.environ["AI_ORCHESTRATOR_HOME"] = str(root)\nfrom orchestrator.cli import main\nraise SystemExit(main())\n'
            fd,tmp=tempfile.mkstemp(prefix='.ai-agent-',dir=bindir)
            try:
                with os.fdopen(fd,'w',encoding='utf-8') as f: f.write(content)
                os.chmod(tmp,0o700)
                # Never replace an unrelated executable.
                if launcher.exists() and 'from orchestrator.cli import main' not in launcher.read_text(encoding='utf-8',errors='replace'): raise RuntimeError(f'Unrelated launcher exists: {launcher}')
                os.replace(tmp,launcher)
                if old: activate('previous',old)
                activate('current',release)
            finally:
                Path(tmp).unlink(missing_ok=True)
        except BaseException:
            if not (home/'current').is_symlink() or (home/'current').resolve()!=release: shutil.rmtree(release)
            raise
    print(f'Runtime: {home}\nRelease: {release}\nLauncher: {launcher}\nConfig retained: {home / "config.json"}')
    print(f'Run: {launcher} doctor')

if __name__=='__main__': main()
