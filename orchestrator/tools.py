"""Bounded project inspection and durable job records for the embedded server."""
import contextlib
import codecs
import fnmatch
import subprocess
import tempfile
import json
import os
from pathlib import Path
import stat
import time

from .events import clean
from .gitstate import snapshot
from .memory import recall, sensitive
from .state import State, identity


class Ledger:
    def __init__(self,root,project,task,run,locks=(),config=None):
        self.config=config or {}
        self.root,self.project,self.task,self.run,self.locks=root,project,task,run,locks

    def open(self):
        return contextlib.closing(State(self.root))

    def begin(self,job,argv,timeout,cwd,scope='unknown'):
        from .state import private_dir
        from .joblog import Spool
        limit=self.config.get('job_log_bytes',16777216)
        budget=self.config.get('job_log_budget',268435456)
        if not 4096<=limit<=budget//2: raise ValueError('Перевірте бюджет журналів')
        streams={}
        with self.open() as db:
            folder=private_dir(db.data/'jobs')
            paths={k:folder/(job['id']+'.'+k) for k in ('stdout','stderr')}
            with db.db:
                db.db.execute('BEGIN IMMEDIATE')
                used=db.one('SELECT coalesce(sum(bytes),0) FROM job_logs WHERE expired=0')[0]
                if used+2*limit>budget:
                    for row in db.all("""SELECT l.* FROM job_logs l JOIN jobs j ON j.id=l.job_id
                        JOIN tasks t ON t.id=j.task_id WHERE l.expired=0 AND j.finished IS NOT NULL
                        AND j.state IN ('completed','failed')
                        AND NOT EXISTS(SELECT 1 FROM evidence e WHERE e.run_id=j.run_id AND e.resolution IN ('unresolved','unknown_outcome'))
                        AND NOT EXISTS(SELECT 1 FROM steps s JOIN workflows w ON w.id=s.workflow WHERE s.task=t.id AND w.state NOT IN ('completed_verified','completed_unverified','failed','cancelled'))
                        AND t.status IN ('done','cancelled') ORDER BY j.finished LIMIT 512"""):
                        for k in paths:
                            old=Path(row[k+'_path'])
                            if old.parent==folder: old.unlink(missing_ok=True)
                        db.db.execute("UPDATE job_logs SET expired=1,complete=0,error='rotation' WHERE job_id=?",(row['job_id'],))
                        used-=row['bytes']
                        if used+2*limit<=budget: break
                if used+2*limit>budget: raise ValueError('Недостатній бюджет журналів')
                db.db.execute("""INSERT INTO jobs(id,project_id,task_id,run_id,command,started,state,timeout)
                    VALUES(?,?,?,?,?,?,'prepared',?)""",(job['id'],self.project,self.task,self.run,
                    clean(json.dumps(argv,ensure_ascii=False)),job['started'],timeout))
                from .verification import hash_data
                db.db.execute('INSERT INTO operation_keys VALUES(?,?)',(job['id'],hash_data([scope,str(cwd),argv])))
                db.db.execute('INSERT INTO job_logs(job_id,cwd,scope,stdout_path,stderr_path,bytes) VALUES(?,?,?,?,?,?)',
                    (job['id'],str(cwd),scope,str(paths['stdout']),str(paths['stderr']),2*limit))
            try:
                for key,path in paths.items(): streams[key]=Spool(path,limit)
                db.write("UPDATE jobs SET state='starting' WHERE id=?",(job['id'],))
                return streams
            except Exception:
                for spool in streams.values(): spool.close()
                db.write("UPDATE jobs SET state='failed',finished=?,reason='log creation' WHERE id=?",(time.time(),job['id']))
                raise

    def process(self,job,pid):
        with self.open() as db:
            db.write("UPDATE jobs SET pid=?,identity=?,state='running' WHERE id=?",(pid,identity(pid),job['id']))

    def finish(self,job,streams):
        for spool in streams.values(): spool.close()
        error=','.join(s.error for s in streams.values() if s.error)
        truncated=any(s.lost for s in streams.values())
        complete=not truncated and job['state'] in ('completed','failed') and job.get('exit_code') is not None
        job.update(complete=complete,truncated=truncated,log_error=error)
        with self.open() as db,db.db:
            db.db.execute('UPDATE jobs SET state=?,exit_code=?,finished=?,reason=? WHERE id=?',
                (job['state'],job.get('exit_code'),job['finished'],job.get('error',job['state']),job['id']))
            db.db.execute('UPDATE job_logs SET complete=?,truncated=?,error=?,bytes=? WHERE job_id=?',
                (complete,truncated,error,sum(s.size for s in streams.values()),job['id']))

    def output(self,key,stream,pos):
        from .joblog import page
        job=self.get(key)
        with self.open() as db:
            info=db.one('SELECT * FROM job_logs WHERE job_id=?',(key,))
            if not info or info['expired']: raise ValueError('Журнал недоступний або ротований')
            text,n=page(info[stream+'_path'],pos)
            return dict(state=job['state'],text=text,next=n,complete=bool(info['complete']),
                        truncated=bool(info['truncated']),log_error=info['error'])

    def get(self,key):
        with self.open() as db:
            row=db.one('SELECT * FROM jobs WHERE project_id=? AND task_id=? AND id=?',(self.project,self.task,key))
            if not row: raise ValueError('Немає job у цьому завданні')
            return dict(row)

    def record(self,name,values):
        with self.open() as db:
            db.write('INSERT INTO tool_calls(run_id,tool,created,detail) VALUES(?,?,?,?)',
                     (self.run,name,time.time(),json.dumps(values)))

    def memory(self,query):
        if sensitive(query): raise ValueError('Чутливий запит')
        with self.open() as db:
            return {'items':[dict(r) for r in recall(db,self.project,query)]}

    def save(self,root):
        snap=snapshot(root)
        with self.open() as db:
            db.checkpoint(self.task,self.run,'mcp',snap)
        return {'fingerprint':snap['fingerprint'],'incomplete':snap['incomplete']}


    def changes(self):
        with self.open() as db:
            row=db.one('''SELECT c.snapshot FROM checkpoints c JOIN tasks t ON c.task_id=t.id
                WHERE t.project_id=? AND t.id=? AND c.run_id=? AND c.phase='before'
                ORDER BY c.id DESC LIMIT 1''',(self.project,self.task,self.run))
        if not row: raise ValueError('Немає контрольної точки запуску')
        return inspection_snapshot(json.loads(row[0]),self.config.get('exclude',()))

    def results(self,name):
        with self.open() as db:
            if name=='verification_results':
                rows=db.all("SELECT name,job,status,fingerprint,created FROM checks WHERE project=? ORDER BY id DESC LIMIT 25",(self.project,))
            else:
                rows=db.all("""SELECT a.path,a.digest,a.size,a.created FROM artifacts a JOIN steps s ON s.id=a.step
                    JOIN workflows w ON w.id=s.workflow WHERE w.project_id=? ORDER BY a.id DESC LIMIT 25""",(self.project,))
            return {'items':[dict(r) for r in rows]}


def inspection_snapshot(snap,exclude):
    changes=[entry for entry in snap.get('changes',[]) if entry['path'].isprintable()
             and allowed(Path(entry['path']),exclude) and not sensitive(entry['path'])]
    return dict(changes=changes,source='checkpoint',truncated=snap.get('changes_truncated',True),
                fingerprint=snap['fingerprint'],branch=clean(snap['branch']),incomplete=snap['incomplete'])


def allowed(path,exclude=()):
    blocked=('.git','.env*','.ssh','.aws','.netrc','*.pem','*.key','*.p12','*.jks','*.keystore',
             '*credential*','*secret*','*token*','auth.json','id_rsa*','id_ed25519*','local.properties')
    return not any(fnmatch.fnmatchcase(part.casefold(),pattern) for part in path.parts for pattern in blocked) and not any(
        path.match(pattern) for pattern in exclude)


@contextlib.contextmanager
def regular(root,relative):
    path=Path(relative)
    if not allowed(path) or path.is_absolute() or not path.parts or any(p in ('..','.git') for p in path.parts):
        raise ValueError('Недопустимий шлях')
    with contextlib.ExitStack() as stack:
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        stack.callback(os.close,fd)
        for part in path.parts[:-1]:
            fd=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
            stack.callback(os.close,fd)
        fd=os.open(path.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        stack.callback(os.close,fd)
        st=os.fstat(fd)
        if st.st_nlink!=1 or not stat.S_ISREG(st.st_mode): raise ValueError('Потрібен звичайний файл')
        yield fd


def read(root,relative,offset):
    with regular(root,relative) as fd:
        return os.pread(fd,32768,offset)


def names(root,exclude=()):
    from .gitstate import command
    with tempfile.TemporaryFile() as out:
        subprocess.run(command(root,'ls-files','-z','--cached','--others','--exclude-standard'),
                       check=True,timeout=20,stdout=out,stderr=subprocess.DEVNULL)
        out.seek(0)
        rest=b''
        while block:=out.read(65536):
            *entries,rest=(rest+block).split(b'\0')
            for entry in entries:
                path=Path(os.fsdecode(entry))
                if allowed(path,exclude): yield str(path)


def match(root,path,query):
    needle=query.encode()
    with regular(root,path) as fd:
        tail=b''
        number=1
        while block:=os.read(fd,65536):
            if b'\0' in block: return
            data=tail+block
            pos=data.find(needle)
            if pos>=0:
                line=number+data.count(b'\n',0,pos)
                return clean(f'{path}:{line} '+data[pos:pos+300].decode(errors='replace').split('\n')[0])
            keep=max(0,len(needle)-1)
            cut=len(data)-keep
            number+=data.count(b'\n',0,cut)
            tail=data[cut:]


def inspect_files(root,name,args,exclude=()):
    offset=args.get('offset',0)
    if type(offset) is not int or offset<0: raise ValueError('offset')
    if name=='read_file':
        if not allowed(Path(args['path']),exclude): raise ValueError('Файл виключено')
        data=read(root,args['path'],offset)
        text,n=codecs.utf_8_decode(data,'strict',len(data)<32768)
        return {'text':clean(text),'next':offset+n}
    query=args.get('query','')
    if not isinstance(query,str) or len(query)>256 or (not query and name=='search_files'): raise ValueError('query')
    rows=[]
    with contextlib.closing(names(root,exclude)) as files:
        for i,path in enumerate(files):
            if i<offset: continue
            if i>=offset+256 or len(rows)>=100: return {'items':rows,'next':i}
            if not path.endswith(args.get('extension','')): continue
            try:
                if name=='search_files':
                    hit=match(root,path,query)
                    if hit: rows.append(hit)
                elif query in path:
                    with regular(root,path): pass
                    if name=='project_tree':
                        for parent in Path(path).parents:
                            if parent!=Path('.') and str(parent) not in rows: rows.append(str(parent))
                    else: rows.append(clean(path))
            except (OSError,ValueError): continue
    return {'items':rows,'next':None}
