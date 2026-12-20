"""Integrity of closed, explicitly declared verification inputs and job evidence."""
import hashlib
import json
import os
from pathlib import Path
import shutil

from .gitstate import digest
from .tools import regular


def hash_data(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def file_id(root,path):
    with regular(root,path) as fd,os.fdopen(os.dup(fd),'rb') as f:
        before=os.fstat(fd)
        value=digest(f)
        after=os.fstat(fd)
        if before.st_ctime_ns!=after.st_ctime_ns or before.st_size!=after.st_size:
            raise ValueError('Файл змінено під час читання')
        return value,after.st_size


def inputs(root,fp,profile,name,argv,spec,env):
    base=[2,str(root),fp,profile,name,argv]
    rules=spec.get('cache',{}).get(name,{})
    if (not isinstance(rules,dict) or set(rules)!={'closed','files','env','tools'}
            or rules['closed'] is not True or not rules['files'] or not rules['tools']
            or not all(isinstance(rules[k],list) and all(isinstance(x,str) and x for x in rules[k])
                       for k in ('env','files','tools'))):
        return hash_data(base),False
    files={}
    for name in rules['files']:
        path=Path(name)
        if path.is_absolute():
            if '..' in path.parts: raise ValueError('input')
            if path.parent.resolve()!=path.parent: raise ValueError('symlink input')
            files[name]=file_id(path.parent,path.name)
        else: files[name]=file_id(root,path)
    tools={}
    for tool in [argv[0],*rules['tools']]:
        binary=shutil.which(tool,path=env.get('PATH')) if '/' not in tool else root/tool
        if not binary: raise ValueError('Інструмент недоступний')
        path=Path(binary).resolve(strict=True)
        with path.open('rb') as f: tools[tool]=(str(path),digest(f))
    return hash_data([base,files,tools,{k:env.get(k) for k in rules['env']}]),True


def logs(state,job):
    r=state.one("""SELECT * FROM job_logs l JOIN jobs j ON j.id=l.job_id
        WHERE job_id=? AND complete AND NOT expired AND NOT truncated AND j.state='completed'
        AND exit_code=0""",(job,))
    if not r: return None
    try:
        files=[file_id(state.data/'jobs',Path(r[k+'_path']).relative_to(state.data/'jobs')) for k in ('stdout','stderr')]
        return hash_data(files) if sum(x[1] for x in files)==r['bytes'] else None
    except (OSError,ValueError): return None


def cached(state,pid,key):
    old=state.one("""SELECT p.job,p.log_hash FROM proofs p JOIN jobs j ON j.id=p.job
        WHERE j.project_id=? AND p.input_hash=? AND p.reusable=1 AND p.version=2
        ORDER BY j.started DESC LIMIT 1""",(pid,key))
    if old and old['log_hash'] and logs(state,old['job'])==old['log_hash']: return old['job']


def artifacts(state,wid):
    result=[]
    for row in state.all("""SELECT a.step,a.path,a.digest,a.size,a.created,o.job,o.input_hash,o.status,
            s.workflow,p.path root FROM artifacts a JOIN steps s ON s.id=a.step JOIN workflows w ON w.id=s.workflow
            JOIN projects p ON p.id=w.project_id LEFT JOIN origins o ON o.artifact=a.id WHERE s.workflow=?""",(wid,)):
        item=dict(row)
        root=item.pop('root')
        try: item['current']=bool(item['job']) and file_id(root,item['path'])==(item['digest'],item['size'])
        except (ValueError,OSError): item['current']=False
        result.append(item)
    return result


def confirm(state,w,step,root,spec,fp):
    """Recheck the latest proof for every command at the commit boundary."""
    from .commands import CommandSupervisor
    runner=CommandSupervisor(root)
    env=runner.command_env()
    for name,argv in spec['checks'].items():
        row=state.one("""SELECT c.*,p.input_hash,p.log_hash FROM checks c JOIN proofs p ON p.job=c.job
            WHERE c.step=? AND c.name=? ORDER BY c.id DESC LIMIT 1""",(step['id'],name))
        if (not row or row['status'] not in ('passed','cached') or row['fingerprint']!=fp
                or (step['role']=='final_verify' and row['status']!='passed')
                or row['input_hash']!=inputs(root,fp,w['profile'],name,argv,spec,env)[0]
                or not row['log_hash'] or row['log_hash']!=logs(state,row['job'])):
            return False
    latest={a['path']:a for a in artifacts(state,w['id']) if a['step']==step['id']}
    return all(latest.get(path,{}).get('current') for path in spec.get('artifacts',[]))
