"""Adapters to the existing project, session and task services."""
import json
import os
from contextlib import contextmanager, closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from .. import runtime, workflow, history, intelligent, model_registry
from ..cli import agent_order
from ..console import current_project, attach_native
from ..engine import load_config
from ..gitstate import repo_root
from ..renderer import UIEvent
from ..state import State
from ..tools import regular
from ..usage import Monitor
from .services import Reader, View, quotas, safe, read_root


@contextmanager
def write_state(ctx):
    state = State(ctx.root)
    try:
        yield state,current_project(state,ctx.path)
    finally:
        state.db.close()


def require_task(state,pid,tid):
    task=state.one('select * from tasks where id=? and project_id=?',(tid,pid))
    if not task:
        raise ValueError('Перевірте ID та проєкт')
    return task


def submit(ctx,v):
    cfg=load_config(ctx.root)
    if cfg!=ctx.cfg:
        raise ValueError('Конфігурація змінилася. Відкрийте інтерфейс заново.')
    cfg['require_mcp'] |= v.get('mcp',False)
    mode=v.get('mode','failover')
    text=v.get('prompt','')
    path=repo_root(ctx.path)
    if v.get('file'):
        if text:
            raise ValueError('Виберіть файл або текст')
        with regular(path,v['file']) as fd:
            text=os.pread(fd,1048577,0).decode()
    request=v.get('request')
    full=cfg['full_access'] and not v.get('safe')
    with write_state(ctx) as (state,p):
        pid=p['id']
        if mode!='failover':
            if any(v.get(k) for k in ('primary','fallback','parent','model','fresh','routing','seconds','no_wait')):
                raise ValueError('Workflow має власні маршрути й очікування')
            wid=workflow.create(state,pid,mode,text,v['revisions'],full,request,cfg['require_mcp'])
            if state.one('select state from workflows where id=?',(wid,))[0]=='running':
                runtime.start(state,pid)
            return View('Workflow',(f'#{wid}',))
        args=SimpleNamespace(primary=v.get('primary'),fallback=v.get('fallback'),wait_seconds=v.get('seconds'))
        order=agent_order(args,cfg)
        if args.primary or args.fallback or v.get('model'):
            cfg['routing_policy']['mode']='fixed'
        elif v.get('routing'):
            cfg['routing_policy']['mode']=v['routing']
        if v.get('model'):
            data=model_registry.cached(ctx.root,cfg,order[0],path)
            if not data or v['model'] not in {m['model'] for m in data['models']}:
                raise ValueError('Оновіть реєстр моделей або виберіть доступну модель')
            cfg['selected_model' if order[0]=='agy' else 'codex_model']=v['model']
        resume=v.get('task')
        if resume:
            t=require_task(state,pid,resume)
            full=full and json.loads(t['options'] or '{}').get('full',True)
            if t['status'] in ('uncertain','interrupted'):
                raise ValueError('Потрібна перевірка наслідків та підтвердження в CLI')
            if t['status'] not in ('paused','paused_quota','pending','failed','needs_review'):
                raise ValueError('Завдання не можна відновити в цьому стані')
            tid=resume
        else:
            parent=v.get('parent')
            if parent:
                require_task(state,pid,parent)
            tid=state.create(pid,text,parent=parent,request=request)
            if v.get('draft') or state.task(tid)['status']!='pending':
                return View('Завдання',(f'#{tid} · '+state.task(tid)['status'],))
        seconds=cfg['wait_seconds'] if args.wait_seconds is None else args.wait_seconds
        runtime.submit(state,tid,cfg,order,full,cfg['auto_wait'] and not v.get('no_wait'),
                       seconds,v.get('fresh',False),detach=True,resume=bool(resume))
        return View('Передано Runtime',(f'#{tid}',),follow=tid)


def control(ctx,v,action):
    with write_state(ctx) as (state,p):
        tid=v['task']
        require_task(state,p['id'],tid)
        runtime.control(state,tid,action)
        return View('Команду передано',(f'#{tid} · {action}',))


def events(ctx,v):
    tid=v['task']
    with closing(Reader(ctx.root)) as db:
        pid=db.project(read_root(ctx.path))
        t=require_task(db,pid,tid)
        after=v.get('after') or 0
        last=db.one('select agent,model,status from runs where task_id=? order by id desc limit 1',(tid,))
        route=' · '.join((last['agent'],last['model'] or '?',last['status'])) if last else 'очікування'
        lines=[]
        previous=None
        rows=db.db.execute("""select e.id,e.task_id,e.created,e.kind,e.run_id,
            substr(e.detail,1,262145) detail,r.agent,r.model
            from events e left join runs r on e.run_id=r.id and r.task_id=e.task_id
            where e.task_id=? and e.id>? order by e.id limit 50""",(tid,after))
        size=0
        for r in rows:
            if size>=32768:
                break
            after=r['id']
            if not r['kind'].startswith('ui.') and r['kind'] not in ('output','transition'):
                continue
            try:
                if len(r['detail'])>262144:
                    raise ValueError
                e=UIEvent.decode(r,r if r['agent'] else None)
                if e.kind=='heartbeat':
                    continue
                text=safe(e.text)
                if len(text)<len(e.text) and len(e.text)>65536:
                    text+='… [скорочено, повний журнал через CLI]'
                current=(e.run,e.key) if e.kind=='assistant_delta' else None
                if current and previous==current:
                    lines[-1]+=text
                    size+=len(text.encode())
                    continue
                previous=current
                line=(f'{e.agent} › {text}' if e.kind.startswith('assistant_')
                      else f"{e.agent or 'Система'} · {e.kind}  {text}")
            except (ValueError,KeyError,TypeError):
                previous=None
                line=f'Пропуск #{after} · перевірте журнал через CLI'
            size+=len(line.encode())
            lines.append(line)
        more=db.one('select 1 from events where task_id=? and id>? limit 1',(tid,after))
        follow=tid if more or t['status'] in (*runtime.ACTIVE,'queued','retry_wait','paused_quota') else 0
        return View(f"#{tid} · {t['status']} · {route} · cursor {after}",tuple(lines),follow=follow,cursor=after)


QUERIES={
    'queue':"""select id,status,next_retry_at,priority from tasks join schedule on task=id
    where project_id=? and result is null order by priority desc,id""",
    'jobs':'select id,task_id,state,exit_code from jobs where project_id=? order by started desc',
    'conversations':'select conversation_id,max(id) from tasks where project_id=? group by 1 order by 2 desc',
    'failover':'select id,task,source_provider,destination_provider,mode,status from failover_history where project_id=? order by id desc',
    'show':'select id,conversation_id,status,created,updated,result from tasks where project_id=? and id=?',
    'tools':'''select e.id,e.tool,e.result,e.exit_code,e.resolution from evidence e join runs r on r.id=e.run_id
               join tasks t on t.id=r.task_id where t.project_id=? and t.id=? order by e.id desc''',
    'context':'''select c.budget,c.estimate,c.since from context_usage c join tasks t on t.id=c.task
                 where t.project_id=? and t.id=?''',
    'history':"""select substr(e.detail,1,1200) from events e join tasks t on t.id=e.task_id
    where t.project_id=? and t.id=? and kind in ('routing_decision','routing_model_decision','routing_capability_decision')
    order by e.id desc""",
}


def records(ctx,v,key,title):
    with closing(Reader(ctx.root)) as db:
        pid=db.project(read_root(ctx.path))
        args=(pid,v['task']) if 'task' in v else (pid,)
        rows=db.all(QUERIES[key]+' limit 50',args) if pid else []
        return View(title,tuple(' · '.join('?' if x is None else safe(x) for x in row) for row in rows))


def sessions(ctx,v):
    with write_state(ctx) as (state,p):
        found=history.discover(p['path'],ctx.cfg,v.get('agent') or None,state=state,project_id=p['id'],
            force_refresh=v['refresh'],search_query=v['search'],sort_by=v['sort'],
            statuses='all' if v['diag'] else ('verified',))
        rows=[]
        for item in found[:50]:
            preview=item.preview[:120] if ctx.cfg['ui'].get('show_previews',True) else ''
            rows.append(f'{item.agent} · {item.sid} · {item.validation_status} · {preview}')
        return View('Сесії · до 50',tuple(rows))


def bind(ctx,v):
    with write_state(ctx) as (state,p):
        items=history.discover(p['path'],ctx.cfg,v['agent'],state=state,project_id=p['id'])
        item=next((i for i in items if i.sid==v['sid']),None)
        if not item:
            raise ValueError('Сесія не підтверджена для цього проєкту')
        tid=attach_native(state,p,item,prompt=v['prompt'],cfg=ctx.cfg,request_id=v['request'])
        return View('Сесію прив’язано',(f'#{tid} · для запуску виберіть Відновити',))


def models(ctx,v):
    agent=v['agent']
    path=repo_root(ctx.path)
    if v['refresh']:
        model_registry.refresh(ctx.root,ctx.cfg,agent,path)
    data=model_registry.cached(ctx.root,ctx.cfg,agent,path)
    if not data:
        return View('Моделі',('Немає актуальних даних',))
    return View('Моделі · '+agent,tuple(r['model']+'  '+', '.join(r['efforts']) for r in data['models']))


def refresh(ctx,v):
    with closing(Monitor(ctx.root,ctx.cfg)) as meter:
        ok=meter.refresh_now()
    return replace(quotas(ctx),header='Квоти' if ok else 'Неповне оновлення · кеш')


def explain(ctx,v):
    with write_state(ctx) as (state,p):
        data=intelligent.explain(state,ctx.cfg,ctx.cfg['order'])
        return View('Маршрут',(*intelligent.format_decision(data),str(intelligent.task_profile(v['prompt']))))


def select_project(ctx,v):
    path=Path(repo_root(v['path']))
    return View('Проєкт',(str(path),),path=path)


def projects(ctx):
    with closing(Reader(ctx.root)) as db:
        if not db.one("select 1 from sqlite_master where name='projects'"):
            return View('Проєкти',())
        return View('Проєкти',tuple(f"{r[0]} · {r[1]}" for r in db.all('select name,path from projects order by id desc limit 50')))


def usage(ctx):
    with closing(Monitor(ctx.root,ctx.cfg)) as meter:
        return View('Використання',tuple(meter.details()))


def command(ctx,v,key):
    """Use the CLI's guarded API for administrative writes; never parse output."""
    import subprocess
    import sys
    import threading
    cwd=repo_root(ctx.path)
    if key in ('review','handoff'):
        with closing(Reader(ctx.root)) as db:
            t=require_task(db,db.project(cwd),v['task'])
            if t['status']!=('done' if key=='review' else 'needs_review'):
                raise ValueError('Недоступно у цьому стані')
        args=[key,str(v['task'])]
        if key=='handoff':
            args+=['--to',v['agent']]
    elif key=='block':
        if not 1<=v['seconds']<=604800:
            raise ValueError('Виберіть 1–604800 секунд')
        args=['quota','set',v['agent'],'--seconds',str(v['seconds'])]
    elif key=='clear':
        args=['quota','clear',v['agent']]
    else:
        args={'probe':['quota','probe'],'pin':['failover','pin-cli']}[key]
    code='import sys; sys.path.insert(0,sys.argv.pop(1)); from orchestrator.cli import main;sys.exit(main())'
    argv=[sys.executable,'-I','-B','-c',code,str(Path(__file__).resolve().parents[2]),*args]
    kw=dict(cwd=cwd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(ctx.root)),close_fds=True)
    if key in ('review','handoff'):
        child=subprocess.Popen(argv,**kw,start_new_session=True)
        threading.Thread(target=child.wait,daemon=True).start()
        return View('Запущено перевірку умов',('Результат дивіться у списку завдань і переходів.',))
    result=subprocess.run(argv,**kw,timeout=55)
    if result.returncode:
        raise ValueError('CLI відхилив дію. Перевірте стан через doctor.')
    return View('Команду виконано',(key,))
