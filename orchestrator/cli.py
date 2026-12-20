import argparse
import signal
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .adapters import SESSION
from .engine import env_for, load_config, local_time, say
from .gitstate import repo_root
from .state import State, backup, lock, private_dir, root_path
from .console import current_project, interactive, show_native, show_native_detail, attach_native, search_memory
from .history import discover
from .quota import parse_usage, blocked_until, strip_agy_startup
from . import mcp, runtime


def run_options(p):
    p.add_argument('--require-mcp',action='store_true')
    p.add_argument('--detach',action='store_true')
    p.add_argument('--request-id')
    p.add_argument('--routing',choices=['fixed','adaptive'],help='Політика першого запуску; явний --primary/--fallback має пріоритет')
    p.add_argument('--primary',choices=['codex','agy'])
    p.add_argument('--fallback',choices=['codex','agy','none'])
    p.add_argument('--full-access',action=argparse.BooleanOptionalAction,default=None,help='Повний доступ (типово так; лише довірені проєкти)')
    p.add_argument('--safe',dest='full_access',action='store_false',help='Обмежений режим CLI')
    p.add_argument('--auto-wait',action=argparse.BooleanOptionalAction,default=None)
    p.add_argument('--wait-seconds',type=int,default=None,help='Максимальне сумарне вікно очікування')
    p.add_argument('--fresh',action='store_true',help='Почати нову сесію кожного агента; залишити спільну пам’ять')
    p.add_argument('--ack-interrupted',action='store_true',help='Підтверджую перевірку залишкових процесів і зовнішніх дій')


def parser():
    p=argparse.ArgumentParser(prog='ai-agent',description='Локальний оркестратор Codex та Antigravity для Termux')
    p.add_argument('--version',action='version',version=__version__)
    p.add_argument('--classic',action='store_true',help='Класична консоль')
    sub=p.add_subparsers(dest='cmd',required=True)
    sub.add_parser('tui',help='Відкрити Control Center (Textual)')
    a=sub.add_parser('start',help='Інтерактивний режим у поточному Git-проєкті'); a.add_argument('prompt',nargs='?'); a.add_argument('--path',default='.'); a.add_argument('--file',type=Path); run_options(a)
    a.add_argument('--mode',choices=('failover','pipeline','verify','review'),default='failover')
    a.add_argument('--max-revisions',type=int,default=2)
    a=sub.add_parser('sessions',help='Пошук та імпорт нативної історії'); ss=a.add_subparsers(dest='action',required=True)
    for action in ('list','import','show','refresh'):
        n=ss.add_parser(action); n.add_argument('--path',default='.'); n.add_argument('--agent',choices=['codex','agy'])
        if action=='list':
            n.add_argument('--search',default=''); n.add_argument('--sort',choices=['time','agent','dialog'],default='time')
            n.add_argument('--refresh',action='store_true'); n.add_argument('--diagnostics',action='store_true')
            n.add_argument('--no-previews',action='store_true')
        elif action=='show':
            n.add_argument('session'); n.add_argument('--no-previews',action='store_true')
        elif action=='import':
            n.add_argument('session'); n.add_argument('--task',type=int); n.add_argument('--prompt')
    a=sub.add_parser('search',help='Пошук у пам’яті поточного проєкту'); a.add_argument('query'); a.add_argument('--path',default='.')
    a=sub.add_parser('index')
    a.add_argument('action',choices=('update','search','symbol','disable'))
    a.add_argument('query',nargs='?',default='')
    a=sub.add_parser('memory')
    a.add_argument('action',choices=('stats','export','import-trusted','delete','archive','edit','add'))
    a.add_argument('value',nargs='?')
    a.add_argument('text',nargs='?')
    for name in ('workflows','queue'): sub.add_parser(name)
    a=sub.add_parser('handoff',help='Передати незавершену успішну спробу')
    a.add_argument('id',type=int)
    a.add_argument('--to',required=True,choices=['agy','codex'])
    a=sub.add_parser('workflow')
    a.add_argument('action',choices=('status','resume','pause','cancel'))
    a.add_argument('--ack',default='')
    a.add_argument('id',type=int)
    a=sub.add_parser('profile')
    a.add_argument('action',choices=('show','trust'))
    a.add_argument('path',nargs='?')
    diag=sub.add_parser('doctor',help='Перевірити CLI, версії, прапорці та MCP-конфігурацію без запитів до моделі')
    a=sub.add_parser('gh-status',help='Перевірити GitHub CLI та стан репозиторію без push'); a.add_argument('--path',default='.')
    a=sub.add_parser('status',help='Завдання та локальні cooldown')
    a.add_argument('--json',action='store_true')
    for name in ('jobs','logs','pause','stop','review','detach'):
        a=sub.add_parser(name)
        a.add_argument('task',type=int,nargs='?')
        if name=='logs':
            a.add_argument('--follow',action='store_true')
            a.add_argument('--after',type=int,default=0)
    a=sub.add_parser('evidence')
    a.add_argument('attempt',type=int)
    a.add_argument('--manual',type=int)
    a.add_argument('--reason',default='')
    a.add_argument('--resolve',nargs=2,type=int,metavar=('FAILED_ID','RETRY_ID'))
    a=sub.add_parser('runtime')
    a.add_argument('action',choices=['start','status','stop'])
    a=sub.add_parser('mcp',help='Вбудований MCP: налаштування та перевірка'); ms=a.add_subparsers(dest='action',required=True)
    a=ms.add_parser('link'); a.add_argument('owner',type=Path); a.add_argument('--path',default='.')
    for action in ('setup','check','status','unlink'):
        r=ms.add_parser(action); r.add_argument('--path',default='.')
    s=sub.add_parser('project'); sp=s.add_subparsers(dest='action',required=True)
    a=sp.add_parser('add'); a.add_argument('name'); a.add_argument('path')
    sp.add_parser('list')
    n=sub.add_parser('new',help='Зареєструвати завдання, але не запускати'); n.add_argument('project'); n.add_argument('prompt',nargs='?'); n.add_argument('--file',type=Path)
    r=sub.add_parser('run',help='Створити та виконати завдання'); r.add_argument('project'); r.add_argument('prompt',nargs='?'); r.add_argument('--file',type=Path); run_options(r)
    r=sub.add_parser('resume',help='Продовжити конкретне завдання'); r.add_argument('task',type=int,nargs='?'); run_options(r)
    diag.add_argument('--failover',action='store_true')
    f=sub.add_parser('failover')
    f.add_argument('action',choices=('list','show','doctor','pin-cli'))
    f.add_argument('id',nargs='?',type=int)
    r=sub.add_parser('attach',help='Прив’язати наявну сесію агента до завдання'); r.add_argument('task',type=int,nargs='?'); r.add_argument('agent',nargs='?',choices=['codex','agy']); r.add_argument('session',nargs='?')
    r.add_argument('--new',action='store_true')
    r=sub.add_parser('note',help='Додати довготривалу нотатку про проєкт'); r.add_argument('project'); r.add_argument('text',nargs='?'); r.add_argument('--file',type=Path)
    r=sub.add_parser('show'); r.add_argument('task',type=int)
    r=sub.add_parser('quota'); q=r.add_subparsers(dest='action',required=True)
    a=q.add_parser('list',help='Локальний cooldown та кеш фактичних квот'); a.add_argument('--refresh',action='store_true'); a.add_argument('--agent',choices=['codex','agy']); a.add_argument('--verbose',action='store_true')
    a=q.add_parser('refresh',help='Оновити фактичні квоти без модельних ходів'); a.add_argument('--agent',choices=['codex','agy']); a.add_argument('--verbose',action='store_true')
    q.add_parser('probe',help='Сумісний запит agy /usage та вимірювання для routing')
    r=sub.add_parser('route',help='Пояснити маршрут за поточними даними'); r.add_argument('action',choices=['explain','history']); r.add_argument('task',type=int,nargs='?'); r.add_argument('--json',action='store_true'); r.add_argument('--routing',choices=['fixed','adaptive']); r.add_argument('--prompt',help='Локальна оцінка складності без запуску')
    r=sub.add_parser('models',help='Реєстр можливостей моделей'); r.add_argument('action',choices=['list','refresh']); r.add_argument('--agent',choices=['codex','agy']); r.add_argument('--json',action='store_true'); r.add_argument('--path',default='.')
    a=q.add_parser('clear'); a.add_argument('agent',choices=['codex','agy','all'])
    a=q.add_parser('set'); a.add_argument('agent',choices=['codex','agy']); g=a.add_mutually_exclusive_group(required=True); g.add_argument('--seconds',type=int); g.add_argument('--until',help='ISO 8601 з часовим поясом')
    r=sub.add_parser('backup',help='Консистентна резервна копія SQLite'); r.add_argument('--output',type=Path)
    return p


def text_arg(args,key):
    text=getattr(args,key,None)
    if args.file:
        if text is not None: raise ValueError('Вкажи або текст, або --file')
        text=args.file.read_bytes().decode('utf-8')
    if not text or not text.strip(): raise ValueError('Потрібен непорожній текст або --file')
    if '\0' in text: raise ValueError('NUL у тексті')
    return text


def agent_order(args,cfg):
    order=list(cfg['order'])
    if args.primary: order=[args.primary]+[a for a in order if a!=args.primary]
    if args.fallback: order=[order[0]]+([args.fallback] if args.fallback not in ('none',order[0]) else [])
    if args.wait_seconds is not None and args.wait_seconds<0: raise ValueError('--wait-seconds має бути невід’ємним')
    return order


def probe(spec, args, timeout=30):
    cmd=list(spec['command']); cmd[0]=os.path.expanduser(cmd[0])
    return subprocess.run(cmd+args,env=env_for(spec),stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,errors='replace',timeout=timeout)


def capabilities_status(cfg):
    from .adapters import capabilities
    for agent,spec in cfg['agents'].items():
        say(f"{agent} SAFE/Review · {capabilities(agent,spec)['review']}")


def doctor(cfg,root):
    capabilities_status(cfg)
    say(f'Python {sys.version.split()[0]} | SQLite {sqlite3.sqlite_version} | {root}')
    say(f'git: {shutil.which("git")} | gh: {shutil.which("gh")}')
    fail=not shutil.which('git')
    for name,spec in cfg['agents'].items():
        try:
            v=probe(spec,['--version'])
            stdout,stderr=(strip_agy_startup(v.stdout),strip_agy_startup(v.stderr)) if name=='agy' else (v.stdout,v.stderr)
            ver=stdout.strip() or stderr.strip()
            if stdout.strip() and stderr.strip():
                from .events import clean,terminal
                say('  CLI stderr: '+terminal(clean(stderr))[:500],'system_warning')
            if v.returncode: fail=True
            say(f'{name}: {ver} (очікується {spec.get("expected_version", "?")})')
            if spec.get('expected_version') not in ver: say('  Увага: версія відрізняється від цільової.'); fail=True
            h=probe(spec,['exec','--help'] if name=='codex' else ['--help'])
            flags=['--json'] if name=='codex' else ['--model','--sandbox','--mode','--print','--output-format','--conversation','--disable-slash-commands']
            missing=[f for f in flags if f not in h.stdout+h.stderr]
            if h.returncode or missing: say(f'  Не підтверджено прапорці: {missing}'); fail=True
            # No implicit MCP modifications, connections or model requests.
            say('  MCP: doctor не змінює конфігурацію; перевір через mcp check.')
            # A stdio MCP is launched by its host; do not start a duplicate daemon.
            try:
                m=probe(spec,['mcp','list'],15)
                say('  MCP list: '+('ai-termux знайдено' if m.returncode==0 and mcp.named_listing(m.stdout) else 'ai-termux не підтверджено'))
            except (OSError,subprocess.SubprocessError): say('  MCP list недоступний')
        except (OSError,subprocess.SubprocessError) as exc:
            say(f'{name}: {exc}'); fail=True
    bridge=mcp.settings(root)
    say('MCP built-in: '+('налаштовано для всіх проєктів' if bridge.get('configured') else 'ai-agent mcp setup'))
    say(f'MCP port {mcp.PORT}: '+('зайнятий' if mcp.port_busy() else 'вільний'))
    return int(fail)


def quotas(state, names=('codex','agy')):
    rows={r['agent']:r for r in state.all('SELECT * FROM quota_state')}
    for a in (*names,*(k for k in sorted(rows) if k.startswith('agy:') and 'agy' in names)):
        r=rows.get(a)
        if r and r['reason']=='quota' and r['blocked_until']>time.time():
            record=state.one('SELECT diagnostic FROM failover_history WHERE source_provider=? AND trigger="quota" ORDER BY id DESC LIMIT 1',(a,))
            if record and record[0]:
                info=json.loads(record[0])
                if info.get('time_quality')=='timestamp': say('Reset провайдера '+local_time(info['reset_at']))
                elif info.get('next_probe_at'): say('Орієнтовна перевірка '+local_time(info['next_probe_at']))
        say(f'{a}: локальний cooldown {r["reason"]} до {local_time(r["blocked_until"])}' if r and r['blocked_until']>time.time() else f'{a}: локального блокування немає (не є перевіркою квоти)')


def main(argv=None):
    os.umask(0o077)
    def interrupt(signum,_frame): raise SystemExit(128+signum)
    signal.signal(signal.SIGTERM,interrupt)
    signal.signal(signal.SIGHUP,interrupt)
    argv=list(sys.argv[1:] if argv is None else argv)
    if argv[:1]==['--classic']: argv[0]='start'
    # Bare launch and bare run flags enter the current-project console.
    if not argv or argv[0].partition('=')[0] in ('--require-mcp','--mode','--max-revisions','--file','--detach','--safe','--full-access','--no-full-access','--auto-wait','--no-auto-wait','--primary','--fallback','--wait-seconds','--path','--fresh','--ack-interrupted','--routing'):
        argv.insert(0,'start')
    args=parser().parse_args(argv)
    state=None
    try:
        root=private_dir(root_path()); cfg=load_config(root)
        if args.cmd=='tui':
            from .tui import launch
            return launch(root,cfg)
        if getattr(args,'require_mcp',False): cfg['require_mcp']=True
        if args.cmd=='doctor' and not args.failover: return doctor(cfg,root)
        state=State(root)
        if args.cmd in ('doctor','failover'):
            from . import failover
            if args.cmd=='failover' and args.action=='pin-cli':
                from .provenance import pin
                print(json.dumps(pin(root,cfg),indent=2))
                return 0
            if args.cmd=='doctor' or args.action=='doctor':
                info=failover.doctor(state,cfg,Path.cwd())
                print(json.dumps(info,ensure_ascii=False,indent=2))
                return 2 if info['status']=='blocked' else 0
            pid=current_project(state)['id']
            if args.action=='show':
                row=state.one('SELECT * FROM failover_history WHERE project_id=? AND id=?',(pid,args.id))
                if not row: raise ValueError('Перехід не знайдено')
                data=dict(row)
                for key in ('diagnostic','manifest'):
                    if data[key]: data[key]=json.loads(data[key])
            else:
                data=[dict(row) for row in state.all("""SELECT id,task,mode,source_provider,destination_provider,
                    status,reason,ack,next_probe_at FROM failover_history WHERE project_id=? ORDER BY id DESC LIMIT 50""",(pid,))]
            print(json.dumps(data,ensure_ascii=False,indent=2))
            return 0
        if args.cmd=='handoff':
            return runtime.handoff(state,current_project(state)['id'],args.id,cfg,args.to)
        if args.cmd in ('index','memory'):
            from . import knowledge,memory
            p=current_project(state)
            pid=p['id']
            if args.cmd=='memory': say(memory.manage(state,pid,args.action,args.value,args.text))
            elif args.action=='update': say(knowledge.refresh(state,pid,p['path'],cfg,force=True))
            elif args.action=='disable':
                with state.db:
                    state.db.execute('DELETE FROM documents WHERE project=?',(pid,))
                    state.db.execute('DELETE FROM catalogs WHERE project=?',(pid,))
            else:
                for row in knowledge.search(state,pid,p['path'],args.query,cfg,args.action=='symbol'): say(row)
            return 0
        if args.cmd in ('workflow','workflows','queue','profile'):
            from . import workflow
            pid=current_project(state)['id']
            if args.cmd=='profile':
                if (args.action=='trust')!=bool(args.path): raise ValueError('profile trust FILE або profile show')
                say(workflow.profile(state,pid,args.path))
            elif args.cmd=='queue':
                for row in state.all('SELECT id,status,next_retry_at,priority FROM tasks JOIN schedule ON task=id WHERE project_id=? AND result IS NULL ORDER BY priority DESC,id LIMIT 50',(pid,)):
                    say(dict(row))
            elif args.cmd=='workflows': workflow.show(state,pid)
            else:
                if args.action!='status': workflow.control(state,pid,args.id,args.action,args.ack)
                workflow.show(state,pid,args.id)
            return 0
        if args.cmd=='evidence':
            from .evidence import Evidence
            if args.manual: Evidence(state,args.attempt,'','').manual(args.manual,args.reason)
            if args.resolve: Evidence(state,args.attempt,'','').resolve(*args.resolve)
            for row in state.all("SELECT id,tool,result,exit_code,resolution,retry_id FROM evidence WHERE run_id=? ORDER BY resolution='unresolved' DESC,id DESC LIMIT 100",(args.attempt,)):
                say(dict(row))
            return 0
        if args.cmd in ('jobs','logs','pause','stop','review','detach','runtime','attach','resume'):
            tid=getattr(args,'task',None)
            if tid is None:
                pid=current_project(state)['id']
                last=state.one("SELECT id FROM tasks WHERE project_id=? ORDER BY (status IN ('running','paused_quota','retry_wait')) DESC,id DESC LIMIT 1",(pid,))
                tid=last[0] if last else None
            else: pid=state.task(tid)['project_id']
            if args.cmd=='runtime':
                if args.action=='stop': state.write('UPDATE runtime_state SET stop=1 WHERE project_id=?',(pid,))
                if args.action=='start': runtime.start(state,pid)
                say('runtime '+('active' if runtime.alive(state,pid) else 'idle'))
                return 0
            if args.cmd=='jobs':
                for row in state.all('SELECT id,task_id,state,exit_code FROM jobs WHERE project_id=? ORDER BY started DESC LIMIT 50',(pid,)): say(dict(row))
                return 0
            if args.cmd=='detach' and tid:
                state.event(tid,None,'detach')
                say('Відстеження завершено. Runtime незалежний.')
                return 0
            if not tid: raise ValueError('Немає завдань')
            args.task=tid
            if args.cmd=='review':
                review=runtime.review(state,tid,cfg)
                return state.task(review)['result'] or 0
            if args.cmd in ('stop','pause'): runtime.control(state,tid,args.cmd); return 0
            if args.cmd=='logs': return runtime.follow(state,tid,args.after,args.follow)
            if args.cmd=='attach' and not args.agent: return runtime.follow(state,tid,'new' if args.new else 0)
        if args.cmd in ('run','resume','start'):
            if args.routing:
                cfg['routing_policy']=cfg['routing_policy']|{'mode':args.routing}
            if args.primary or args.fallback:
                cfg['routing_policy']=cfg['routing_policy']|{'mode':'fixed'}
            if args.full_access is None:
                prior=state.task(args.task)['options'] if args.cmd=='resume' else None
                args.full_access=json.loads(prior)['full'] if prior else cfg['full_access']
            if args.auto_wait is None: args.auto_wait=cfg['auto_wait']
            if args.wait_seconds is None: args.wait_seconds=cfg['wait_seconds']
        if args.cmd=='start': return interactive(state,cfg,args,agent_order(args,cfg))
        elif args.cmd=='mcp':
            cwd=repo_root(args.path)
            if args.action in ('link','unlink'):
                mcp.link(root,cfg,cwd,getattr(args,'owner',None))
                say('Локальну прив’язку MCP оновлено')
            elif args.action=='setup':
                with lock(private_dir(Path.home()/'.cache/ai-orchestrator/registration')):
                    mcp.setup(root,cfg,cwd)
                with mcp.managed(root,cfg,cwd,required=True,execute=True): pass
            elif args.action=='check':
                with mcp.managed(root,cfg,cwd,required=True,execute=True): pass
            else:
                b=mcp.settings(root); say('MCP: '+('універсальний, налаштовано' if b.get('configured') else 'не налаштовано')); say(f'Поточний проєкт: {cwd}; порт {mcp.PORT}: '+('зайнятий' if mcp.port_busy() else 'вільний'))
            return 0
        elif args.cmd=='sessions':
            from .history import VALIDATION_STATUSES
            project=current_project(state,args.path)
            if args.action=='list':
                statuses=tuple(x for x in VALIDATION_STATUSES if x!='verified') if args.diagnostics else ('verified',)
                items=discover(project['path'],cfg,args.agent,state=state,project_id=project['id'],
                               statuses=statuses,force_refresh=args.refresh,
                               search_query=args.search,sort_by=args.sort)
                show_native(items,cfg['ui'],show_previews=not args.no_previews,diagnostic=args.diagnostics)
            elif args.action=='refresh':
                items=discover(project['path'],cfg,args.agent,state=state,project_id=project['id'],force_refresh=True)
                show_native(items,cfg['ui'])
            elif args.action=='show':
                all_items=discover(project['path'],cfg,args.agent,state=state,project_id=project['id'],statuses='all')
                matches=[i for i in all_items if i.sid==args.session or (len(args.session)>=6 and i.sid.startswith(args.session))]
                if not matches: raise ValueError('Сесію не знайдено')
                if len(matches)>1: raise ValueError('Уточніть UUID сесії')
                show_native_detail(matches[0],cfg['ui'],show_previews=not args.no_previews)
            else:
                items=discover(project['path'],cfg,args.agent,state=state,project_id=project['id'])
                matches=[i for i in items if i.sid==args.session or args.session=='latest' or (len(args.session)>=8 and i.sid.startswith(args.session))]
                if not matches: raise ValueError('Сесію не знайдено в поточному проєкті')
                if len(matches)>1 and args.session!='latest': raise ValueError('Уточніть UUID сесії')
                if args.task is None and not args.prompt: raise ValueError('Вкажи --task або --prompt')
                attach_native(state,project,matches[0],args.task,args.prompt,cfg)
        elif args.cmd=='search':
            for k,r,b in search_memory(state,current_project(state,args.path),args.query): say(f'{k} {r}: {b}')
        elif args.cmd=='gh-status':
            project=current_project(state,args.path)
            if not shutil.which('gh'): raise RuntimeError('gh не встановлено')
            q=subprocess.run(['gh','repo','view','--json','nameWithOwner,url,defaultBranchRef'],cwd=project['path'],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=40)
            say(q.stdout if q.returncode==0 else q.stderr[-2000:]); return q.returncode
        elif args.cmd=='project':
            if args.action=='add':
                root_dir=repo_root(args.path)
                matches=[p for p in state.all('SELECT * FROM projects') if mcp.same_path(p['path'],root_dir)]
                if matches:
                    if len(matches)!=1 or matches[0]['name']!=args.name: raise ValueError('Цей Git-проєкт уже зареєстровано; ai-agent project list')
                    say(f'{args.name}: {root_dir} (вже зареєстровано)')
                else: state.write('INSERT INTO projects(name,path) VALUES(?,?)',(args.name,root_dir)); say(f'{args.name}: {root_dir}')
            else:
                for p in state.all('SELECT * FROM projects ORDER BY name'): say(f'{p["name"]}: {p["path"]}')
        elif args.cmd in ('new','run'):
            p=state.project(args.project); prompt=text_arg(args,'prompt')
            order=agent_order(args,cfg) if args.cmd=='run' else None
            tid=state.create(p['id'],prompt,request=getattr(args,'request_id',None)); say(f'Створено завдання #{tid}')
            if args.cmd=='run': return runtime.submit(state,tid,cfg,order,args.full_access,args.auto_wait,args.wait_seconds,args.fresh,args.ack_interrupted,args.detach)
        elif args.cmd=='resume':
            return runtime.submit(state,args.task,cfg,agent_order(args,cfg),args.full_access,args.auto_wait,args.wait_seconds,args.fresh,args.ack_interrupted,args.detach,True)
        elif args.cmd=='attach':
            t_row=state.task(args.task)
            if not args.session or not SESSION.fullmatch(args.session): raise ValueError('Потрібен повний UUID сесії')
            from .history import verify_native_resume
            ok_att,v_status,v_reason,_=verify_native_resume(
                state,t_row['project_id'],t_row['path'],cfg,args.agent,args.session,allow_explicit_untracked=True
            )
            if not ok_att:
                raise ValueError(f'Сесія не належить цьому проєкту: {v_status} ({v_reason})')
            state.session(args.task,args.agent,args.session)
            state.event(args.task,None,'manual_session_attach',json.dumps({'agent':args.agent,'session_id':args.session}))
            say('Сесію прив’язано. Переконайся, що вона належить цьому Git-проєкту.')
        elif args.cmd=='note':
            from .memory import remember
            if not remember(state,state.project(args.project)['id'],'constraint',text_arg(args,'text')):
                raise ValueError('Чутливі дані не індексуються')
            say('Нотатку збережено.')
        elif args.cmd=='status':
            if args.json:
                from .console import route_status
                blocked=dict(state.all('SELECT agent,blocked_until FROM quota_state'))
                items=[]
                for task in state.all('SELECT id,project_id,conversation_id,status,created,updated,result,options FROM tasks ORDER BY id DESC LIMIT 50'):
                    last=state.one('SELECT agent,model,started,finished,status FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1',(task['id'],))
                    data=dict(task)
                    preferred=(json.loads(data.pop('options') or '{}').get('order') or cfg['order'])[0]
                    data.update(route_status(preferred,last,task,blocked,time.time()))
                    data['agent']=data['last_agent']
                    items.append(data)
                print(json.dumps(items))
                return 0
            capabilities_status(cfg)
            for t in state.all('SELECT t.*,p.name FROM task_text t JOIN projects p ON p.id=t.project_id ORDER BY t.id DESC LIMIT 30'): say(f'#{t["id"]} [{t["status"]}] {t["name"]}: {t["prompt"][:100]}')
            quotas(state)
        elif args.cmd=='show':
            t=state.task(args.task); say(json.dumps(dict(t),ensure_ascii=False,indent=2))
            for r in state.all('SELECT * FROM runs WHERE task_id=? ORDER BY id',(args.task,)): say(json.dumps(dict(r),ensure_ascii=False,indent=2))
            for r in state.all('SELECT * FROM sessions WHERE task_id=?',(args.task,)): say(json.dumps(dict(r),ensure_ascii=False))
            for r in state.all('SELECT * FROM checkpoints WHERE task_id=? ORDER BY id',(args.task,)): say(json.dumps(dict(r),ensure_ascii=False))
        elif args.cmd=='models':
            from .model_registry import cached, refresh
            cwd=Path(args.path).expanduser().resolve(strict=True)
            if not cwd.is_dir(): raise ValueError('models: expected directory')
            try: cwd=Path(repo_root(cwd))
            except (OSError,RuntimeError,subprocess.SubprocessError): pass
            results={}; failed=False
            for agent in (args.agent,) if args.agent else ('codex','agy'):
                try:
                    item=refresh(root,cfg,agent,cwd) if args.action=='refresh' else cached(root,cfg,agent,cwd)
                    results[agent]={'status':'ok' if item else 'unknown_or_stale','models':item['models'] if item else [],'observed_at':item['observed_at'] if item else None}
                except (OSError,ValueError,RuntimeError,TimeoutError,subprocess.SubprocessError):
                    results[agent]={'status':'unavailable','models':[],'observed_at':None}; failed=True
            if args.json: print(json.dumps(results,ensure_ascii=False,indent=2))
            else:
                for agent,item in results.items():
                    say(agent+': '+('моделі доступні' if item['status']=='ok' else 'немає актуального каталогу'))
                    for row in item['models']:
                        efforts=', '.join(row['efforts']) or 'reasoning: не оголошено'
                        say('  '+row['model']+(' (типова)' if row['default'] else '')+' · '+efforts)
                if args.action=='list': say('Оновлення: ai-agent models refresh')
            return 2 if failed else 0
        elif args.cmd=='route':
            from .intelligent import explain, format_decision
            if args.action=='history':
                if args.task is None or args.prompt is not None: raise ValueError('route history TASK_ID')
                task=state.task(args.task)
                if not mcp.same_path(task['path'],repo_root('.')): raise ValueError('Інший проєкт')
                data=[json.loads(r[0]) for r in state.all("SELECT detail FROM events WHERE task_id=? AND kind IN ('routing_decision','routing_model_decision','routing_capability_decision') ORDER BY id DESC LIMIT 20",(args.task,))]
            else:
                if args.task is not None: raise ValueError('route explain не приймає task ID')
                if args.routing: cfg['routing_policy']=cfg['routing_policy']|{'mode':args.routing}
                data=explain(state,cfg,cfg['order'])
                if args.prompt is not None:
                    from .model_registry import classify_task, codex_plan
                    data['task_profile']=classify_task(args.prompt)
                    if data['mode']=='adaptive' and data['next_candidate']=='codex':
                        cwd=Path.cwd()
                        try: cwd=Path(repo_root(cwd))
                        except (OSError,RuntimeError,subprocess.SubprocessError): pass
                        data['model_plan']=codex_plan(root,cfg,cwd,data['task_profile'],discover=False)
            # Machine-readable, no prompt bodies or credentials.
            if args.json:
                print(json.dumps(data,ensure_ascii=False,indent=2))
            else:
                for item in data if isinstance(data,list) else [data]:
                    for line in format_decision(item): say(line)
                if not data: say('Немає адаптивних рішень для завдання.')
            return 0
        elif args.cmd=='quota':
            if args.action in ('list','refresh'):
                from .usage import Monitor
                meter=Monitor(state.root,cfg)
                refresh=args.action=='refresh' or args.refresh
                try:
                    names=(args.agent,) if args.agent else ('codex','agy')
                    ok=meter.refresh_now(names) if refresh else True
                    from .quota_view import summary
                    if args.verbose:
                        quotas(state,names)
                        for line in meter.details(names): say(line)
                    else:
                        for line in summary(meter,state,names): say(line)
                    if not refresh: say('Оновити: ai-agent quota refresh')
                    if refresh and not ok: say('Не всі запитані квоти оновлено: перевірте статус, повторіть після завершення активного probe.')
                    return 0 if ok else 2
                finally: meter.close()
            elif args.action=='probe':
                from .usage import shared_agy_usage
                try:
                    q=shared_agy_usage(state.root,cfg['agents']['agy'],os.getcwd(),timeout=35.0,cfg=cfg)
                    groups=parse_usage(q.raw_data,cfg.get('agy_quota_family'))
                except (OSError,ValueError,TypeError,subprocess.SubprocessError,NotImplementedError) as exc:
                    from .events import clean,terminal
                    say('Квота agy недоступна: '+terminal(clean(str(exc)))[:240],'system_warning')
                    return 2
                if not groups: say('Формат квоти невідомий; локальний стан не змінено.'); return 2
                for name,windows in groups:
                    say(name)
                    for window,v in windows.items(): say(f'  {window}: вимкнено' if v['remaining'] is None else f'  {window}: {v["remaining"]*100:.2f}% залишку; reset: {local_time(v["reset"]) if v["reset"] else "невідомо"}')
                if q.source=='agy usage table (rounded)':
                    say('Округлене табличне спостереження; routing і cooldown не змінено.')
                    return 0
                from .routing import observe
                observe(state,groups,cfg['quota_ttl'],observed_at=q.observed_at)
                until=blocked_until(groups)
                if until and cfg.get('agy_quota_family'):
                    existing=state.one('SELECT * FROM quota_state WHERE agent=?',('agy',))
                    if not existing or existing['reason']!='manual': state.block('agy',until,'measured_quota')
                return 0
            elif args.action=='clear':
                state.write("UPDATE failover_transitions SET mode='manual_resume',reason='quota clear' WHERE destination IS NULL AND status IN ('checkpoint_saved','deferred')")
                if args.agent=='all': state.write('DELETE FROM quota_state')
                elif args.agent=='agy': state.write("DELETE FROM quota_state WHERE agent='agy' OR agent LIKE 'agy:%'")
                else: state.write('DELETE FROM quota_state WHERE agent=?',(args.agent,))
                say('Локальний cooldown скинуто. Це не відновлює квоту провайдера.')
            else:
                if args.seconds is not None:
                    if args.seconds<=0: raise ValueError('seconds > 0')
                    until=time.time()+args.seconds
                else:
                    d=dt.datetime.fromisoformat(args.until.replace('Z','+00:00'))
                    if d.tzinfo is None: raise ValueError('Потрібен часовий пояс')
                    until=d.timestamp()
                    if until<=time.time(): raise ValueError('Дата має бути в майбутньому')
                state.block(args.agent,until,'manual'); quotas(state)
        elif args.cmd=='backup':
            dest=args.output or private_dir(root/'backups')/f'orchestrator-{time.strftime("%Y%m%d-%H%M%S")}.db'
            dest=backup(state.db,dest.expanduser())
            say(f'Копія БД: {dest} (без окремих файлів журналів)')
        return 0
    except KeyboardInterrupt:
        say('Перервано. Перевір status перед відновленням.'); return 130
    except (OSError,ValueError,RuntimeError,sqlite3.Error,subprocess.SubprocessError,KeyError,TypeError) as exc:
        say(f'Помилка: {exc}'); return 1
    finally:
        if state: state.close()

if __name__=='__main__': sys.exit(main())
