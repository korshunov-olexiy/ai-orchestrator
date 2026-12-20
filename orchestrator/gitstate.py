"""Read-only fingerprints. Never follow a changed symlink into another tree."""
import hashlib
import os
import stat
import subprocess
import tempfile
from pathlib import Path


def command(path, *args):
    return ['git','--no-optional-locks','-c','core.fsmonitor=false','-c','core.quotepath=false',
            '-C',str(path),*args]


def git(path, *args, allow_failure=False):
    p = subprocess.run(command(path,*args),capture_output=True,timeout=30,text=True,errors='replace')
    if p.returncode and not allow_failure:
        raise RuntimeError(f'git {args[0]}: {p.stderr.strip()}')
    return p.stdout.strip() if not p.returncode else ''


def repo_root(path):
    p=Path(path).expanduser().resolve(strict=True)
    return str(Path(git(p,'rev-parse','--show-toplevel')).resolve(strict=True))


def digest(file):
    h = hashlib.sha256()
    for block in iter(lambda:file.read(131072), b''):
        h.update(block)
    return h.hexdigest()


def git_digest(root,*args):
    with tempfile.TemporaryFile() as buf:
        subprocess.run(command(root,*args),stdout=buf,stderr=subprocess.PIPE,check=True,timeout=60)
        buf.seek(0)
        return digest(buf)


def quick(path):
    """For display only. Never use to validate results."""
    return git_digest(path,'status','--short','--branch','--untracked-files=normal')


def hidden(root):
    records=subprocess.check_output(command(root,'ls-files','-v','-z'),timeout=60)
    return [row[:1]+b'  '+row[2:] for row in records.split(b'\0')
            if row[:1].islower() or row.startswith(b'S ')]


def stamp(meta):
    return meta.st_dev,meta.st_ino,meta.st_mode,meta.st_size,meta.st_ctime_ns,meta.st_mtime_ns


def snapshot(path):
    root=repo_root(path)
    if not os.path.samefile(root,path):
        raise RuntimeError('Змінився кореневий каталог Git.')
    snap = dict(root=root,branch=git(root,'symbolic-ref','--quiet','--short','HEAD',allow_failure=True),
                head=git(root,'rev-parse','--verify','HEAD',allow_failure=True),incomplete=False)
    status = command(root,'status','--porcelain=v1','-z','--no-renames','--untracked-files=all')
    raw = subprocess.check_output(status,timeout=60)
    snap['status']=raw[:12000].replace(b'\0',b'\n').decode(errors='replace')
    snap['status_truncated']=len(raw)>12000
    # Preserve path boundaries even if a file name contains newlines.
    entries=raw[:12000].split(b'\0')[:-1]
    snap['changes']=[dict(status=e[:2].decode('ascii'),path=e[3:].decode(errors='replace'))
                     for e in entries[:80]]
    snap['changes_truncated']=len(entries)>80 or snap['status_truncated']
    index=git_digest(root,'ls-files','--stage','-z')
    files = hashlib.sha256(raw)
    hidden_entries=hidden(root)
    sparse={e[3:] for e in hidden_entries if e[:1].upper()==b'S'}
    seen={}
    for entry in raw.split(b'\0')+hidden_entries:
        if not entry: continue
        name = Path(root)/os.fsdecode(entry[3:])
        try:
            if name.parent.resolve()!=name.parent or not name.is_relative_to(root):
                raise ValueError()
            meta = name.lstat()
            seen[name]=stamp(meta)
            files.update(entry+b'\0'+str(meta.st_mode).encode()+b':')
            if stat.S_ISLNK(meta.st_mode):
                files.update(hashlib.sha256(os.fsencode(os.readlink(name))).digest())
            elif stat.S_ISREG(meta.st_mode):
                with open(name,'rb',opener=lambda p,f:os.open(p,f|os.O_NOFOLLOW|os.O_NONBLOCK)) as f:
                    if stamp(os.fstat(f.fileno()))!=stamp(meta): raise ValueError()
                    files.update(digest(f).encode())
                if name.lstat().st_ctime_ns!=meta.st_ctime_ns: snap['incomplete']=True
            else:  # nested repository, submodule or device
                snap['incomplete']=True
        except FileNotFoundError:
            files.update(entry+b'\0deleted')
            if seen.get(name) is not None: snap['incomplete']=True
            seen[name]=None
            if b'D' not in entry[:2] and entry[3:] not in sparse: snap['incomplete']=True
        except (ValueError,OSError):
            snap['incomplete']=True
    snap['files']=files.hexdigest()
    snap['index']=git_digest(root,'ls-files','--stage','-z')
    for field,diff_args in [('staged',['--cached']),('unstaged',[])]:
        snap[field]=git_digest(root,'diff','--no-ext-diff','--no-textconv','--no-color','--full-index',*diff_args)
    for name,previous in seen.items():
        try: current=stamp(name.lstat())
        except FileNotFoundError: current=None
        except OSError:
            snap['incomplete']=True
            continue
        if previous!=current: snap['incomplete']=True
    if (hidden_entries!=hidden(root) or index!=snap['index'] or raw!=subprocess.check_output(status,timeout=60) or
            snap['head']!=git(root,'rev-parse','--verify','HEAD',allow_failure=True)):
        snap['incomplete']=True
    snap['fingerprint']=hashlib.sha256(repr(snap).encode()).hexdigest()
    return snap
