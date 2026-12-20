"""Guarded administrative actions. Suppress raw provider output and credentials."""
import json
import subprocess
import time
from pathlib import Path

from .. import __version__, failover, knowledge, mcp, memory, runtime, workflow
from ..evidence import Evidence
from ..gitstate import repo_root, snapshot
from ..provenance import BUILD
from ..state import backup, lock, private_dir
from .services import View
from .workspace import write_state, require_task


def listing(title,rows):
    return View(title,tuple(' · '.join('?' if x is None else str(x) for x in r) for r in rows))


def workflows(ctx,v=None):
    with write_state(ctx) as (s,p):
        if not v:
            return listing('Workflow · режим, стан, ревізії',s.all(
                'select id,mode,state,revisions,max_revisions from workflows where project_id=? order by id desc limit 50',(p['id'],)))
        wid=v['workflow']
        if v['action']!='status':
            workflow.control(s,p['id'],wid,v['action'],v['ack'])
        return listing(f'Workflow #{wid} · етапи і перевірки',s.all("""
            select s.id,s.role,s.state,s.task,s.attempts,c.name,c.status from steps s
            join workflows w on s.workflow=w.id left join checks c on c.step=s.id
            where w.project_id=? and w.id=? order by s.id desc,c.id desc limit 100""",(p['id'],wid)))


def profile(ctx,v=None):
    with write_state(ctx) as (s,p):
        path=None
        if v:
            path=(Path(p['path'])/v['file']).absolute()
            if path.is_symlink() or not path.resolve().is_relative_to(Path(p['path'])):
                raise ValueError('Перевірте шлях профілю')
        checksum,spec=workflow.profile(s,p['id'],path)
        return View('Профіль перевірок',(checksum,*spec['checks'].keys()))


def notes(ctx,v=None,*,op):
    v=v or {}
    with write_state(ctx) as (s,p):
        pid=p['id']
        if op=='search':
            return listing('Пам’ять · FTS5',memory.recall(s,pid,v['query']))
        if op=='list':
            return listing('Пам’ять',s.all("""select id,category,trust,source from tagged
                where active and project_id=? order by id desc limit 50""",(pid,)))
        if op in ('export','import-trusted'):
            if not v['value'].isidentifier():
                raise ValueError('Назва без шляху й розширення')
            directory=private_dir(ctx.root/'exports')
            path=directory/(v['value']+'.jsonl')
            if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink!=1)):
                raise ValueError('Недопустимий файл')
            v=dict(v,value=str(path))
        data=memory.manage(s,pid,op,v.get('value'),v.get('text'))
        return View('Пам’ять · '+op,(str(data),))


def index(ctx,v):
    with write_state(ctx) as (s,p):
        key=v['action']
        pid=p['id']
        if key=='update':
            return View('Індекс',(str(knowledge.refresh(s,pid,p['path'],ctx.cfg,force=True)),))
        if key=='disable':
            with s.db:
                s.db.execute('delete from documents where project=?',(pid,))
                s.db.execute('delete from catalogs where project=?',(pid,))
            return View('Індекс вимкнено',())
        return View('Збіги',tuple(str(r) for r in knowledge.search(s,pid,p['path'],v['query'],ctx.cfg,key=='symbol')))


def evidence(ctx,v):
    with write_state(ctx) as (s,p):
        run=v['run']
        if not s.one('select 1 from runs r join tasks t on r.task_id=t.id where r.id=? and t.project_id=?',(run,p['id'])):
            raise ValueError('Перевірте проєкт і номер спроби')
        service=Evidence(s,run,'','')
        if v['action']=='manual':
            service.manual(v['item'],v['reason'])
        if v['action']=='resolve':
            service.resolve(v['item'],v['retry'])
        return listing('Докази',s.all('select id,tool,result,exit_code,resolution,retry_id from evidence where run_id=? order by id desc limit 100',(run,)))


def system(ctx,v=None,*,op):
    with write_state(ctx) as (s,p):
        pid=p['id']
        if op=='runtime':
            if v['action']=='start':
                runtime.start(s,pid)
            elif v['action']=='stop':
                s.write('update runtime_state set stop=1 where project_id=?',(pid,))
            return View('Runtime',('active' if runtime.alive(s,pid) else 'idle',))
        if op=='backup':
            dest=private_dir(ctx.root/'backups')/f'ui-{time.time_ns()}.db'
            return View('Резервна копія',(str(backup(s.db,dest)),))
        if op=='checkpoint':
            require_task(s,pid,v['task'])
            snap=snapshot(p['path'])
            s.checkpoint(v['task'],None,'manual',snap)
            return View('Контрольна точка',(snap['fingerprint'],'неповна' if snap['incomplete'] else 'повна'))
        if op=='doctor':
            data=failover.doctor(s,ctx.cfg,p['path'])
            keys=('version','build','private','sqlite','memory','free_bytes','registration','status')
            rows=[f'{key} · {data.get(key,"?")}' for key in keys]
            for agent in ('codex','agy'):
                for key in ('cli','version','history','mcp'):
                    rows.append(f'{agent} · {key} · {data[agent].get(key,"?")}')
            return View('Діагностика',tuple(rows))
        if op=='github':
            result=subprocess.run(['gh','repo','view','--json','nameWithOwner,defaultBranchRef'],
                cwd=p['path'],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=40,check=True)
            data=json.loads(result.stdout)
            return View('GitHub',(data['nameWithOwner'],(data['defaultBranchRef'] or {}).get('name') or '?'))
        if op=='installation':
            return View('Інсталяція',(__version__,BUILD,str(ctx.root)))
        raise ValueError('Невідома операція')


def bridge(ctx,v=None):
    cwd=repo_root(ctx.path)
    if v:
        key=v['action']
        if not ctx.cfg['full_access']:
            raise ValueError('Адміністрування MCP недоступне в SAFE')
        if key in ('link','unlink'):
            if key=='link' and not v['owner']:
                raise ValueError('Потрібен каталог власника')
            mcp.link(ctx.root,ctx.cfg,cwd,Path(v['owner']).expanduser() if key=='link' else None)
        if key=='setup':
            with lock(private_dir(Path.home()/'.cache/ai-orchestrator/registration')):
                mcp.setup(ctx.root,ctx.cfg,cwd)
        if key in ('setup','check'):
            with mcp.managed(ctx.root,ctx.cfg,cwd,required=True,execute=True):
                pass
    data=mcp.settings(ctx.root)
    return View('MCP',('Налаштовано' if data.get('configured') else 'Без реєстрації',
                       'Порт зайнято' if mcp.port_busy() else 'Порт вільний'))


def project_add(ctx,v):
    from ..state import State
    from contextlib import closing
    path=repo_root(v['path'])
    with closing(State(ctx.root)) as state, state.db:
        state.db.execute('BEGIN IMMEDIATE')
        matches=[row['name'] for row in state.all('select name,path from projects') if mcp.same_path(row['path'],path)]
        if not matches:
            state.db.execute('insert into projects(name,path) values(?,?)',(v['name'],path))
        elif matches!=[v['name']]:
            raise ValueError('Робоче дерево вже зареєстровано')
    return View('Проєкт зареєстровано',(path,))


def transition(ctx,v):
    with write_state(ctx) as (s,p):
        row=s.one("""select task,mode,source_provider,destination_provider,status,reason,
                  next_probe_at,ack,destination_result from failover_history where project_id=? and id=?""",
                  (p['id'],v['number']))
        return View('Перехід',tuple(f'{key} · {row[key]}' for key in row.keys()) if row else ())


def session_info(ctx,v):
    from ..history import discover
    with write_state(ctx) as (s,p):
        found=discover(p['path'],ctx.cfg,v['agent'],state=s,project_id=p['id'])
        item=next((x for x in found if x.sid==v['sid']),None)
        if not item:
            raise ValueError('Немає перевіреної сесії')
        lines=(item.agent,item.sid,item.validation_status,f'Пропусків {item.warnings}')
        if ctx.cfg['ui'].get('show_previews',True):
            lines+=(item.preview,item.last_preview)
        return View('Нативна сесія',lines)
