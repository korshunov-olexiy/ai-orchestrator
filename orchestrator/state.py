import contextlib
import fcntl
import json
import os
import sqlite3
import time
from pathlib import Path

import uuid
from .schema import SCHEMA, TRANSITIONS, HOTFIX, PIPELINE, KNOWLEDGE, INTEGRITY
from .memory import sensitive

def root_path():
    return Path(os.environ.get('AI_ORCHESTRATOR_HOME', str(Path.home()/'.local/share/ai-orchestrator'))).expanduser().resolve()

def private_dir(path):
    ensure_private(path)
    if path.is_symlink(): raise ValueError('Символічне посилання замість приватного каталогу')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path != Path.home(): path.chmod(0o700)
    return path

@contextlib.contextmanager
def lock(root):
    with (root/'run.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('Інший процес оркестратора вже працює.') from exc
        yield handle.fileno()

class State:
    def __init__(self, root):
        self.root = private_dir(root)
        self.data = private_dir(root/'state-v6')
        path=self.data/'runtime.db'
        if any(Path(str(path)+suffix).is_symlink() for suffix in ('','-wal','-shm','-journal')):
            raise ValueError('SQLite symlink')
        self.db = sqlite3.connect(path,timeout=5)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=5000')
        self.db.execute('PRAGMA foreign_keys=ON')
        version=self.db.execute('PRAGMA user_version').fetchone()[0]
        if not version and self.one("SELECT 1 FROM sqlite_master LIMIT 1"):
            version=self.db.execute('PRAGMA user_version').fetchone()[0] or -1
        if version not in (0,6):
            self.db.close()
            raise RuntimeError('Несумісна база у state-v6')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA journal_size_limit=4194304')
        if not version:
            with self.db:
                self.db.executescript('BEGIN IMMEDIATE;'+SCHEMA)
                self.db.executemany('INSERT OR IGNORE INTO transitions VALUES(?,?)',
                                    ((src,dst) for src,edges in TRANSITIONS.items() for dst in edges.split()))
                self.db.execute('PRAGMA user_version=6')
        if not self.one("SELECT 1 FROM sqlite_master WHERE name='unresolved'"): self.db.executescript("BEGIN IMMEDIATE;"+HOTFIX+"COMMIT;")

        if not self.one("SELECT 1 FROM sqlite_master WHERE name='ready_tasks'"):
            self.db.executescript('BEGIN IMMEDIATE;'+PIPELINE+'COMMIT;')

        if not self.one("SELECT 1 FROM sqlite_master WHERE name='tagged'"):
            self.db.executescript('BEGIN IMMEDIATE;'+KNOWLEDGE+'COMMIT;')

        if not self.one("SELECT 1 FROM sqlite_master WHERE name='resolutions'"):
            self.db.executescript('BEGIN IMMEDIATE;'+INTEGRITY+'COMMIT;')

        if not self.one("SELECT 1 FROM sqlite_master WHERE name='failover_history'"):
            from .failover import SCHEMA as assurance
            self.db.executescript('BEGIN IMMEDIATE;'+assurance+'COMMIT;')

        self.db.execute('''CREATE TABLE IF NOT EXISTS execution_provenance(
            run INTEGER PRIMARY KEY REFERENCES runs, budget INTEGER REFERENCES budgets,
            observation TEXT NOT NULL, mcp_ready INTEGER, launched REAL, prompt_hash TEXT)''')
        self.db.execute('''CREATE VIEW IF NOT EXISTS quota_probes AS
            SELECT id,route,window,remaining,reset observed_reset,observed attempted_at,
            CASE WHEN status!='temporarily_unavailable' THEN observed END observed_at,
            CASE WHEN status!='temporarily_unavailable' THEN observed+ttl END expires_at,
            CASE WHEN status='temporarily_unavailable' THEN 'failed' ELSE 'success' END probe_status,
            (SELECT max(b.observed) FROM quota_observations b WHERE b.id<=a.id
                AND b.status!='temporarily_unavailable' AND (b.route=a.route OR a.route='agy')) last_successful_observation,
            status FROM quota_observations a''')
        self.db.execute('''CREATE VIEW IF NOT EXISTS quota_windows AS
            SELECT p.*,o.source,p.attempted_at+min(o.ttl,120,
                CASE WHEN o.reset>p.attempted_at THEN o.reset-p.attempted_at ELSE 120 END) next_probe_at
            FROM quota_probes p JOIN quota_observations o ON p.id=o.id''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS workflow_policy(
            workflow INTEGER PRIMARY KEY REFERENCES workflows,settings TEXT NOT NULL)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS session_catalog(
            provider TEXT NOT NULL,
            source_path TEXT NOT NULL,
            session_id TEXT NOT NULL,
            source_identity TEXT NOT NULL,
            device INTEGER NOT NULL,
            inode INTEGER NOT NULL,
            file_size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            ctime_ns INTEGER NOT NULL,
            project_identity TEXT NOT NULL DEFAULT '',
            structural_status TEXT NOT NULL DEFAULT 'ok',
            known_workspaces TEXT NOT NULL DEFAULT '[]',
            validation_status TEXT NOT NULL,
            validation_reason TEXT NOT NULL DEFAULT '',
            verified_offset INTEGER NOT NULL DEFAULT 0,
            prefix_sha256 TEXT NOT NULL DEFAULT '',
            head_sha256 TEXT NOT NULL DEFAULT '',
            boundary_sha256 TEXT NOT NULL DEFAULT '',
            first_user_preview TEXT NOT NULL DEFAULT '',
            last_user_preview TEXT NOT NULL DEFAULT '',
            last_activity REAL NOT NULL DEFAULT 0,
            warnings INTEGER NOT NULL DEFAULT 0,
            parser_version INTEGER NOT NULL,
            validated_at REAL NOT NULL,
            PRIMARY KEY(provider,source_path))''')
        cat_cols={r[1] for r in self.db.execute('PRAGMA table_info(session_catalog)')}
        if 'prefix_sha256' not in cat_cols:
            with self.db:
                self.db.execute("ALTER TABLE session_catalog ADD COLUMN prefix_sha256 TEXT NOT NULL DEFAULT ''")
        self.db.execute('''CREATE INDEX IF NOT EXISTS session_catalog_project
            ON session_catalog(project_identity,validation_status,last_activity DESC)''')
        self.db.execute('''CREATE INDEX IF NOT EXISTS session_catalog_sid
            ON session_catalog(provider,session_id)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS native_history_quarantine(
            project_id INTEGER NOT NULL REFERENCES projects,
            agent TEXT NOT NULL,
            session_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL,
            quarantined_at REAL NOT NULL,
            PRIMARY KEY(project_id,agent,session_id))''')

        from .performance import ensure_indexes
        try:
            ensure_indexes(self.db)
        except BaseException:
            self.db.close()
            raise

    def storage_config(self):
        path=self.root/"config.json"
        if path.is_symlink(): raise ValueError("config.json symlink")
        return json.loads(path.read_text()) if path.exists() else {}

    def create(self, project, prompt, parent=None, request=None, *, generated=False):
        if not generated and not (request and self.one("SELECT 1 FROM tasks WHERE request_id=?",(request,))):
            check_capacity(self,self.storage_config())
        if not prompt.strip() or '\0' in prompt or len(prompt.encode())>1048576:
            raise ValueError('Потрібен текст до 1 MiB без NUL. Розділіть запит або вкажіть файл у проєкті.')
        if request and request.startswith('workflow/') and not generated: raise ValueError('Зарезервований ID')
        request=request or uuid.uuid4().hex
        if len(request)>128: raise ValueError('Задовгий request ID')
        now=time.time()
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            existing=self.one('SELECT * FROM task_text WHERE request_id=?',(request,))
            if existing:
                if existing['project_id']!=project or existing['prompt']!=prompt:
                    raise ValueError('Конфлікт request ID')
                return existing['id']
            if parent:
                prev=self.task(parent)
                if prev['project_id']!=project or prev['status'] in ('uncertain','interrupted'):
                    raise ValueError('Перевірте діалог та попередню операцію')
                cid=prev['conversation_id']
            else:
                cid=self.db.execute('INSERT INTO conversations(project_id,created) VALUES(?,?)',(project,now)).lastrowid
            mid=self.db.execute("INSERT INTO messages(conversation_id,role,body,created) VALUES(?,'user',?,?)",
                                (cid,prompt,now)).lastrowid
            tid=self.db.execute('INSERT INTO tasks(project_id,conversation_id,message_id,request_id,created,updated) VALUES(?,?,?,?,?,?)',
                                (project,cid,mid,request,now,now)).lastrowid
            if not generated and not sensitive(prompt):
                self.db.execute("""INSERT INTO memory_items(project_id,conversation_id,kind,message_id,source,created,trust)
                    VALUES(?,?,'requirement',?,'user',?,'user')""",(project,cid,mid,now))
            return tid

    def page(self, table, owner, after=0, limit=50):
        field={'messages':'conversation_id','events':'task_id','runs':'task_id'}[table]
        return self.all(f'SELECT * FROM {table} WHERE {field}=? AND id>? ORDER BY id LIMIT ?',
                        (owner,after,max(1,min(limit,100))))

    def one(self, sql, args=()):
        return self.db.execute(sql,args).fetchone()
    def all(self, sql, args=()):
        return self.db.execute(sql,args).fetchall()
    def write(self, sql, args=()):
        with self.db:
            return self.db.execute(sql,args).lastrowid
    def task_status(self, task, status):
        self.write('UPDATE tasks SET status=?,updated=? WHERE id=?',(status,time.time(),task))
    def project(self, name):
        p=self.one('SELECT * FROM projects WHERE name=?',(name,))
        if not p: raise RuntimeError(f'Невідомий проєкт: {name}')
        return p
    def task(self, task_id):
        t=self.one('SELECT t.*,p.name,p.path FROM task_text t JOIN projects p ON p.id=t.project_id WHERE t.id=?',(task_id,))
        if not t: raise RuntimeError(f'Невідоме завдання: {task_id}')
        return t
    def event(self,task,run,kind,detail=''):
        sql='INSERT INTO events(task_id,run_id,created,kind,detail) VALUES(?,?,?,?,?)'
        if kind.startswith('ui.'):
            # Commit alongside the evidence batch, never commit its transaction here.
            execute=self.db.execute if self.db.in_transaction else self.write
            execute(sql,(task,run,time.time(),kind,detail))
        else:
            self.write(sql,(task,run,time.time(),kind,detail[:4000] if kind!='output' else detail))
    def checkpoint(self, task, run, phase, snap):
        self.write('INSERT INTO checkpoints(task_id,run_id,phase,created,snapshot) VALUES(?,?,?,?,?)',(task,run,phase,time.time(),json.dumps(snap,ensure_ascii=False)))
    def bind(self, task, agent, session):
        cid=self.task(task)['conversation_id']
        old=self.one('SELECT * FROM native_sessions WHERE agent=? AND session_id=?',(agent,session))
        if old and old['conversation_id']!=cid: raise ValueError('UUID належить іншому діалогу')
        self.db.execute('UPDATE native_sessions SET active=0 WHERE conversation_id=? AND agent=?',(cid,agent))
        if old:
            self.db.execute('UPDATE native_sessions SET active=1 WHERE id=?',(old['id'],))
            return old['id']
        return self.db.execute("""INSERT INTO native_sessions(conversation_id,agent,generation,session_id)
             SELECT ?,?,coalesce(max(generation),0)+1,? FROM native_sessions WHERE conversation_id=? AND agent=?""",
             (cid,agent,session,cid,agent)).lastrowid

    def session(self,task,agent,session):
        with self.db: return self.bind(task,agent,session)

    def retire(self,task,agent):
        self.write('UPDATE native_sessions SET active=0 WHERE conversation_id=? AND agent=?',
                   (self.task(task)['conversation_id'],agent))
    def block(self, agent, until, reason):
        self.write('INSERT INTO quota_state VALUES(?,?,?) ON CONFLICT(agent) DO UPDATE SET blocked_until=excluded.blocked_until,reason=excluded.reason',(agent,until,reason))
    def close(self): self.db.close()


def ensure_private(path):
    resolved = Path(path).resolve()
    if resolved.parts[1:2] in (('storage',), ('sdcard',), ('mnt',)):
        raise ValueError('Приватні дані слід зберігати в HOME Termux')
    return resolved


def backup(db, dest):
    dest = ensure_private(dest)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with contextlib.closing(sqlite3.connect(dest)) as target:
            db.backup(target)
            if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise RuntimeError('Помилка перевірки копії SQLite')
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    return dest


def identity(pid):
    try:
        # starttime in /proc/<pid>/stat disambiguates PID reuse.
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()
        return stat[19] if stat[0] != 'Z' else 'zombie'
    except (OSError, IndexError):
        return ''


def check_capacity(state,cfg):
    """Admission limit. Leave room for recovery and active transactions."""
    budget=cfg.get('storage_budget',2*1024**3)
    if type(budget) is not int or budget<=0: raise ValueError('storage_budget')
    fs=os.statvfs(state.data)
    if fs.f_bavail*fs.f_frsize<64*1024**2:
        raise RuntimeError('Менше ніж 64 MiB вільного місця. Призупинено нові завдання.')
    # During a burst, avoid re-walking history for each queued prompt.
    until,limit=getattr(state,'capacity_checked',(0,None))
    if time.monotonic()<until and budget==limit: return
    used=0
    for base in (state.data,state.root/'backups'):
        for folder,_,files in os.walk(base):
            for file in files:
                try: used+=(Path(folder)/file).lstat().st_size
                except FileNotFoundError: continue
                if used>=budget:
                    raise RuntimeError('Досягнуто storage_budget. Перевірте приватне сховище.')
    if budget-used>64*1024**2:
        state.capacity_checked=(time.monotonic()+5,budget)
