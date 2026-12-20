"""Project-scoped snapshots. Connections never cross worker boundaries."""
import sqlite3
import time
from functools import lru_cache
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from ..events import clean
from ..gitstate import git, repo_root
from ..mcp import same_path
from ..quota_view import summary
from ..state import State, ensure_private
from ..usage import Monitor


def safe(value):
    return ''.join(c for c in clean(str(value)[:65536]) if c.isprintable() or c in '\n\t')


@dataclass(frozen=True)
class View:
    header: str
    lines: tuple[str, ...]
    before: int = 0
    follow: int = 0
    cursor: int = 0
    path: Path | None = None
    revision: str = ""


@dataclass(frozen=True)
class Workspace:
    root: Path
    path: Path
    cfg: dict
    width: int
    before: int = 0


class Reader:
    all = State.all
    one = State.one

    def __init__(self, root):
        folder = ensure_private(root) / 'state-v6'
        path = folder / 'runtime.db'
        if folder.is_symlink() or any(Path(str(path)+s).is_symlink() for s in ('','-shm','-wal','-journal')):
            raise ValueError('SQLite symlink')
        self.db = sqlite3.connect(path.as_uri()+'?mode=ro' if path.exists() else ':memory:',
                                  uri=True, timeout=.5)
        self.db.row_factory = sqlite3.Row
        self.db.execute('pragma query_only=on')

    def close(self):
        self.db.close()

    def project(self, path):
        if not self.one("select 1 from sqlite_master where name='projects'"):
            return None
        rows = [r for r in self.db.execute('select * from projects') if
                r['path'] == path or same_path(r['path'], path)]
        if len(rows)>1:
            raise ValueError('Дублікати проєкту')
        return rows[0]['id'] if rows else None


@lru_cache(maxsize=16)
def _read_root(path,identity,epoch):
    return repo_root(path)


def read_root(path):
    # Only cache a previously checked root with its own Git marker. Mutations
    # always call current_project/repo_root, never this presentation shortcut.
    marker=Path(path)/'.git'
    if not marker.exists():
        return repo_root(path)
    a,b=Path(path).stat(),marker.stat()
    return _read_root(str(path),(a.st_dev,a.st_ino,b.st_dev,b.st_ino),int(time.monotonic()/5))


@lru_cache(maxsize=16)
def _branch(path,epoch):
    return git(path,'branch','--show-current') or 'HEAD'


def overview(ctx):
    path = read_root(ctx.path)
    branch = _branch(path,int(time.monotonic()/5))
    with closing(Reader(ctx.root)) as db:
        pid = db.project(path)
        task = db.one("""select id,status,created,updated,result from tasks where project_id=?
                       order by status='running' desc,id desc limit 1""",(pid,)) if pid else None
        run = db.one('select id,agent,started,finished,model,full_access from runs where task_id=? order by id desc limit 1',
                     (task['id'],)) if task else None
        mcp=db.one('select mcp_ready from execution_provenance where run=?',(run['id'],)) if run else None
        queued = db.one("select count(*) from tasks where project_id=? and status='queued'",(pid,))[0] if pid else 0
    parts = [Path(path).name,branch,'#%s %s'%(task['id'],task['status']) if task else 'idle']
    if run:
        active = task['status']=='running' and not run['finished']
        parts += ['активний' if active else 'останній',run['agent'],run['model'] or '?']
    parts += ['пріоритет '+ctx.cfg['order'][0], 'FULL ACCESS' if
              (run['full_access'] if run and active else ctx.cfg['full_access']) else 'SAFE',
              f'черга {queued}', 'MCP '+({0:'ні',1:'так'}.get(mcp[0],'?') if mcp else '?')]
    if task:
        end=time.time() if task['result'] is None else task['updated']
        parts.append(f"{max(0,int(end-task['created']))} с")
    return View(safe(' · '.join(parts)),tuple(map(safe, parts)))


def tasks(ctx):
    with closing(Reader(ctx.root)) as db:
        pid = db.project(read_root(ctx.path))
        rows = db.all("""select id,status,conversation_id from tasks where project_id=?
                      and id<? order by id desc limit 51""",(pid,ctx.before or 2**63-1)) if pid else []
    return View('Завдання',tuple('#%s   %s   діалог %s'%tuple(r) for r in rows[:50]),
                rows[49]['id'] if len(rows)>50 else 0)


def quotas(ctx):
    with closing(Reader(ctx.root)) as db, closing(Monitor(ctx.root,ctx.cfg)) as meter:
        if not db.one("select 1 from sqlite_master where name='quota_state'"):
            return View('Квоти',('Немає локальних даних',))
        return View('Квоти · кеш',tuple(summary(meter,db,width=ctx.width)))
