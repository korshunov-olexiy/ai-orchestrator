"""Simple terminal interface and portable history commands."""
import json
import os
import time
from pathlib import Path
from .engine import say
from . import runtime
from .gitstate import repo_root
from .history import discover, import_session
from . import __version__, mcp
from . import renderer,usage


def current_project(state,path='.'):
    root=repo_root(path)
    with state.db:
        state.db.execute('BEGIN IMMEDIATE')
        return register_project(state,root)


def register_project(state,root):
    matches=[p for p in state.all('SELECT * FROM projects') if p['path']==root or mcp.same_path(p['path'],root)]
    if len(matches)>1: raise RuntimeError('Дублікати одного Git-проєкту в БД; потрібна ручна перевірка, дані не об’єднуємо автоматично.')
    if matches:
        p=matches[0]
        if p['path']!=root:
            state.db.execute('UPDATE projects SET path=? WHERE id=?',(root,p['id']))
            return state.project(p['name'])
        return p
    name=Path(root).name or 'project'; base=name; i=2
    while state.one('SELECT id FROM projects WHERE name=?',(name,)): name=f'{base}-{i}'; i+=1
    state.db.execute('INSERT INTO projects(name,path) VALUES(?,?)',(name,root))
    return state.project(name)


def create_task(state,project,prompt,cfg):
    return state.create(project['id'],prompt)


def _fit_ellipsis(text,limit):
    limit=max(12,limit)
    excerpt=renderer.fit(text,limit)
    if renderer.cells(text)>limit:
        excerpt=renderer.fit(text,max(1,limit-1)).rstrip()+'…'
    return excerpt


def _session_state_label(s, diagnostic=False):
    cid=getattr(s,'conversation_id',None)
    tstatus=getattr(s,'task_status','')
    if cid:
        base=f'діалог #{cid}'+(f' ({tstatus})' if tstatus else '')
    else:
        base='історична сесія'
    if diagnostic:
        vstat=getattr(s,'validation_status','unknown')
        vreason=getattr(s,'validation_reason','')
        base+=f' · {vstat}'+(f': {vreason}' if vreason else '')
    return base


def show_native(items, ui=None, *, show_previews=True, diagnostic=False):
    import shutil
    width=max(32,shutil.get_terminal_size((100,24)).columns)
    allow_previews=show_previews and (ui is None or ui.get('show_previews',True) is not False)
    for i,s in enumerate(items,1):
        short_id=(s.sid[:8] if s.sid else '????????')
        state_label=_session_state_label(s,diagnostic=diagnostic)
        if width<72:
            stamp=time.strftime('%m-%d %H:%M',time.localtime(s.modified)) if s.modified else '—'
            say(_fit_ellipsis(f'{i:2}. {s.agent:5} · {short_id} · {stamp}',width-1))
            say('    '+_fit_ellipsis(state_label,width-5))
        else:
            stamp=time.strftime('%Y-%m-%d %H:%M',time.localtime(s.modified)) if s.modified else '—'
            say(_fit_ellipsis(f'{i:3}. {s.agent:5} · {short_id} · {stamp} · {state_label}',width-1))
        if allow_previews:
            first_p=getattr(s,'preview','')
            last_p=getattr(s,'last_preview','')
            indent='    ' if width<72 else '      '
            if first_p:
                say(indent+'Тема: '+_fit_ellipsis(first_p,width-len(indent)-7))
            if last_p and last_p!=first_p:
                say(indent+'Останній: '+_fit_ellipsis(last_p,width-len(indent)-11))
    if not items:
        if diagnostic:
            say('Неперевірених або відхилених записів історії не знайдено.')
        else:
            say('Відповідних нативних сесій не знайдено для поточного каталогу. Перевір history paths у config.json.')


def show_native_detail(item, ui=None, *, show_previews=True):
    allow_previews=show_previews and (ui is None or ui.get('show_previews',True) is not False)
    stamp=time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(item.modified)) if item.modified else 'невідомо'
    cid=getattr(item,'conversation_id',None)
    tid=getattr(item,'task_id',None)
    tstatus=getattr(item,'task_status','')
    sqlite_state=(f'діалог #{cid}'+(f', завдання #{tid} ({tstatus})' if tid else '')
                  if cid else 'історична сесія (unknown у SQLite)')
    say(f'Агент: {item.agent}')
    say(f'UUID: {item.sid or "невідомо"}')
    say(f'Валідація: {getattr(item,"validation_status","unknown")} ({getattr(item,"validation_reason","") or "ok"})')
    say(f'Остання активність: {stamp}')
    say(f'Робочий каталог: {item.workspace or "невідомо"}')
    roots=getattr(item,'known_workspaces',())
    if roots and len(roots)>1:
        say('Відомі workspace: '+', '.join(roots))
    say(f'Стан у SQLite: {sqlite_state}')
    say(f'Попередження: {item.warnings}')
    if allow_previews:
        say('Початкова тема: '+(getattr(item,'preview','') or '—'))
        say('Останній запит: '+(getattr(item,'last_preview','') or getattr(item,'preview','') or '—'))


def attach_native(state,project,item,tid=None,prompt=None,cfg=None,request_id=None):
    import uuid
    from .history import WorkspaceResolver,read_session,verify_item_stat_unchanged,_write_history_in_tx
    from .memory import sensitive
    from .state import check_capacity
    resolver=WorkspaceResolver(project['path'])
    if not resolver.valid:
        raise ValueError('Каталог проєкту недоступний')
    if tid is None:
        if not prompt or not prompt.strip() or '\0' in prompt or len(prompt.encode())>1048576:
            raise ValueError('Вкажи поточне завдання або --task. Історія не є новим дорученням.')
        check_capacity(state,state.storage_config())
    req=request_id or uuid.uuid4().hex
    if len(req)>128 or req.startswith('workflow/'):
        raise ValueError('Некоректний request ID')
    orig_tid=tid
    for attempt in range(2):
        # Phase 1: full single-descriptor validation and parsing outside any SQLite transaction.
        read_session(item,project['path'],cfg)
        # Phase 2: short atomic BEGIN IMMEDIATE transaction re-verifying file stat, bindings, and task state.
        now=time.time()
        tid=orig_tid
        try:
            with state.db:
                state.db.execute('BEGIN IMMEDIATE')
                if not verify_item_stat_unchanged(item):
                    raise RuntimeError('_stat_race')
                proj_row=state.one('SELECT id,path FROM projects WHERE id=?',(project['id'],))
                if not proj_row or not resolver.belongs(proj_row['path']):
                    raise ValueError('Проєкт змінився; повторіть команду')
                bound=state.one('''SELECT n.id,n.conversation_id,c.project_id FROM native_sessions n
                    JOIN conversations c ON c.id=n.conversation_id WHERE n.agent=? AND n.session_id=?''',
                    (item.agent,item.sid))
                if bound and bound['project_id']!=project['id']:
                    raise ValueError('Сесія належить іншому проєкту')
                if tid is not None:
                    target=state.task(tid)
                    if target['project_id']!=project['id']: raise ValueError('Сесія іншого проєкту')
                    if target['status'] in (*runtime.ACTIVE,'done','cancelled','uncertain','interrupted'):
                        raise ValueError(f"Не можна змінити прив’язку сесії для завдання зі станом {target['status']}")
                    if bound and bound['conversation_id']!=target['conversation_id']:
                        raise ValueError(f"Сесія вже прив’язана до діалогу #{bound['conversation_id']}")
                else:
                    existing_req=state.one('SELECT * FROM task_text WHERE request_id=?',(req,))
                    if existing_req:
                        if existing_req['project_id']!=project['id'] or existing_req['prompt']!=prompt:
                            raise ValueError('Конфлікт request ID')
                        tid=existing_req['id']
                    elif bound:
                        cid=bound['conversation_id']
                        prev=state.one('''SELECT t.id,t.status,m.body AS prompt FROM tasks t
                            JOIN messages m ON m.id=t.message_id WHERE t.conversation_id=?
                            ORDER BY t.id DESC LIMIT 1''',(cid,))
                        if prev and prev['status'] in ('uncertain','interrupted'):
                            raise ValueError(f"Діалог #{cid} очікує перевірки завдання #{prev['id']} (/continue {prev['id']})")
                        if prev and prev['status'] in runtime.ACTIVE:
                            raise ValueError(f"Діалог #{cid} вже виконує завдання #{prev['id']} (/attach або /continue {prev['id']})")
                        if prev and prev['status']=='pending' and prev['prompt']==prompt:
                            tid=prev['id']
                        else:
                            mid=state.db.execute("INSERT INTO messages(conversation_id,role,body,created) VALUES(?,'user',?,?)",
                                                 (cid,prompt,now)).lastrowid
                            tid=state.db.execute('INSERT INTO tasks(project_id,conversation_id,message_id,request_id,created,updated) VALUES(?,?,?,?,?,?)',
                                                 (project['id'],cid,mid,req,now,now)).lastrowid
                            if not sensitive(prompt):
                                state.db.execute("""INSERT INTO memory_items(project_id,conversation_id,kind,message_id,source,created,trust)
                                    VALUES(?,?,'requirement',?,'user',?,'user')""",(project['id'],cid,mid,now))
                    else:
                        cid=state.db.execute('INSERT INTO conversations(project_id,created) VALUES(?,?)',(project['id'],now)).lastrowid
                        mid=state.db.execute("INSERT INTO messages(conversation_id,role,body,created) VALUES(?,'user',?,?)",
                                             (cid,prompt,now)).lastrowid
                        tid=state.db.execute('INSERT INTO tasks(project_id,conversation_id,message_id,request_id,created,updated) VALUES(?,?,?,?,?,?)',
                                             (project['id'],cid,mid,req,now,now)).lastrowid
                        if not sensitive(prompt):
                            state.db.execute("""INSERT INTO memory_items(project_id,conversation_id,kind,message_id,source,created,trust)
                                VALUES(?,?,'requirement',?,'user',?,'user')""",(project['id'],cid,mid,now))
                cur_t=state.task(tid)
                if cur_t['status'] in (*runtime.ACTIVE,'done','cancelled','uncertain','interrupted'):
                    raise ValueError(f"Не можна прив’язати сесію до завдання зі станом {cur_t['status']}")
                _write_history_in_tx(state.db,project['id'],item,resolver.project_identity)
                state.bind(tid,item.agent,item.sid)
                state.db.execute('INSERT OR IGNORE INTO task_history VALUES(?,?,?)',(tid,item.agent,item.sid))
            say(f'Сесію {item.agent} прив’язано до #{tid}: {len(item.messages)} повідомлень, пропусків {item.warnings}.')
            return tid
        except RuntimeError as exc:
            if str(exc)=='_stat_race' and attempt==0:
                continue
            raise ValueError('Файл нативної сесії змінився під час імпорту; повторіть команду') from exc
    raise ValueError('Файл нативної сесії змінився під час імпорту; повторіть команду')


def search_memory(state, project, query):
    from .memory import recall
    return [(r['kind'],r['id'],r['excerpt']) for r in recall(state,project['id'],query)]


HELP = """Текст продовжує діалог. Завершіть рядок символом \\ для переносу.
/new [текст] — окреме завдання
/continue [ID] або Enter — відновити завдання
/sessions [codex|agy|search ТЕКСТ|sort time|agent|dialog|refresh|show UUID|diag|previews on|off]
/tasks — список    /agent [codex|agy|auto]    /model [ID|auto]
/quota [refresh] [verbose] — квоти    /routing [fixed|adaptive] — політика    /mcp — стан моста
/usage — квоти і контекст    /tools — виклики та результати
/ui minimal|compact|verbose|plain    /theme default|bright|mono
/search текст    /context — бюджет та сесії
/checkpoint — знімок Git    /status — стан
/logs — підсумок запусків    /settings — параметри
/pipeline ТЕКСТ  /verify  /workflow [pause|resume|cancel|status] [ID] [причина]  /progress  /profile
/conversations  /queue  /jobs  /file ШЛЯХ  /review
/memory [тип текст | archive ID | replace ID тип текст]
/pause  /resume  /stop  /attach [history|new]  /detach
Ctrl+C під час перегляду повертає до вводу
/backup — копія SQLite    /help    /quit"""


def route_status(preferred,last,task,blocked,now):
    agent=last['agent'] if last else None
    current=agent if last and last['status']=='running' else None
    model=last['model'] if last else None
    return dict(preferred_agent=preferred,current_agent=current,last_agent=agent,last_model=model,
        active_route=(current,model) if current else None,
        route_availability='cooldown' if blocked.get(preferred,0)>now else 'unknown',
        task_elapsed=max(0,int((task['updated'] if task['result'] is not None else now)-task['created'])) if task else 0,
        attempt_elapsed=max(0,int((last['finished'] or now)-last['started'])) if last else 0)


def follow_up(state, project, prompt, cfg, parent):
    return state.create(project['id'],prompt,parent)


def read_prompt(ui):
    lines=[input(renderer.prompt(ui))]
    while lines[-1].endswith('\\'):
        lines[-1]=lines[-1][:-1]
        lines.append(input('… '))
    return '\n'.join(lines)


def interactive(state,cfg,args,order):
    import shutil
    import subprocess
    import textwrap
    from .gitstate import snapshot,git,quick
    from .state import backup,private_dir
    from .routing import models_for
    from .cli import quotas
    project=current_project(state,args.path)
    pid=project['id']; cwd=project['path']
    full=cfg['full_access'] if args.full_access is None else args.full_access
    wait=cfg['auto_wait'] if args.auto_wait is None else args.auto_wait
    seconds=cfg['wait_seconds'] if args.wait_seconds is None else args.wait_seconds
    if args.file:
        if args.prompt is not None: raise ValueError('Вкажіть текст або --file')
        args.prompt=args.file.read_bytes().decode('utf-8')
    from . import workflow
    if getattr(args,'mode','failover')!='failover':
        if args.primary or args.fallback or args.fresh or args.wait_seconds not in (None,cfg['wait_seconds']) or args.auto_wait not in (None,cfg['auto_wait']):
            raise ValueError('Workflow використовує маршрути й очікування з config.json')
        return workflow.launch(state,pid,args.mode,args.prompt or '',args.max_revisions,full,args.detach,args.request_id,require_mcp=cfg['require_mcp'])
    if args.prompt is not None:
        task=state.create(pid,args.prompt,request=args.request_id)
        return runtime.submit(state,task,cfg,order,full,wait,seconds,args.fresh,args.ack_interrupted,args.detach)
    if not os.isatty(0): raise RuntimeError('Для неінтерактивного запуску: ai-agent start "завдання"')
    try:
        import readline
        import re
        commands=sorted(set(re.findall(r'/[a-z]+',HELP)))
        readline.set_completer_delims(' ')
        readline.set_completer(lambda text,n: ([c for c in commands if c.startswith(text)]+[None])[n])
        readline.parse_and_bind('tab: complete')
        readline.set_history_length(200)
    except ImportError: pass
    if cfg['auto_resume'] and not runtime.alive(state,pid) and (state.one(
            "SELECT 1 FROM tasks WHERE project_id=? AND options IS NOT NULL AND result IS NULL",(pid,)) or state.one(
            "SELECT 1 FROM workflows WHERE project_id=? AND state='running'",(pid,))):
        runtime.start(state,pid)
    latest=state.one('SELECT id FROM tasks WHERE project_id=? ORDER BY updated DESC,id DESC LIMIT 1',(pid,))
    current=latest[0] if latest else None
    active=args.primary
    fresh=args.fresh

    def last_run():
        return state.one('SELECT r.* FROM runs r JOIN tasks t ON t.id=r.task_id WHERE conversation_id=(SELECT conversation_id FROM tasks WHERE id=?) ORDER BY r.id DESC LIMIT 1',(current,))

    def routes():
        last=last_run()
        attached=state.one('SELECT agent FROM sessions WHERE task_id=?',(current,))
        first=active or (attached[0] if attached and not last else order[0])
        if args.fallback=='none' and active: return [active]
        return [first]+[x for x in order if x!=first] if first in order or active else order

    meter=usage.monitor(state,cfg)
    meter.refresh()
    ui=cfg['ui']

    def context_info():
        run=state.one('''SELECT r.agent,n.session_id FROM runs r LEFT JOIN native_sessions n
            ON n.id=r.native_id WHERE r.task_id=? ORDER BY r.id DESC LIMIT 1''',(current,))
        value=meter.context(run,cwd)
        extra=state.one('SELECT estimate,budget FROM context_usage WHERE task=?',(current,))
        return 'Вікно '+value+' · додатково '+(f'≈{extra[0]}/{extra[1]}' if extra else f"?/{cfg['context_tokens']}")

    def status(detail=False):
        last=last_run()
        branch=git(cwd,'symbolic-ref','--short','HEAD',allow_failure=True) or 'HEAD'
        info=route_status(routes()[0],last,state.task(current) if current else None,
                          dict(state.all('SELECT agent,blocked_until FROM quota_state')),time.time())
        label=('активний ' if info['current_agent'] else 'останній ')+(info['last_agent'] or '—')
        blocked=', '.join(f'{r[0]} {int(r[1]-time.time())} с' for r in state.all('SELECT agent,blocked_until FROM quota_state WHERE blocked_until>?',(time.time(),)))
        bridge='очікує' if mcp.settings(state.root).get('configured') and cfg['bridge']['auto_start'] else 'вимкнено'
        queued=state.one("SELECT count(*) FROM tasks WHERE project_id=? AND status='queued'",(pid,))[0]
        jobs=state.one("SELECT count(*) FROM jobs WHERE project_id=? AND state='running'",(pid,))[0]
        if last and last['status']=='running':
            bridge='активний' if cfg['bridge']['auto_start'] else 'вимкнено'
        if last and last['status']=='running':
            ready=state.one('SELECT mcp_ready FROM execution_provenance WHERE run=?',(last['id'],))
            bridge='активний' if ready and ready[0] else 'не підтверджено'
        if not detail and renderer.mode(ui) in ('compact','minimal'):
            width=shutil.get_terminal_size().columns
            fields=[project['name']+'/'+branch,label,info['last_model'] or '?',
                    f"#{current} {state.task(current)['status']}" if current else 'новий діалог']
            if renderer.mode(ui)=='compact':
                fields+=['пріоритет '+info['preferred_agent'],'MCP '+bridge,'FULL ACCESS' if full else 'SAFE']
            print(renderer.style(' · '.join(fields),'system',ui))
            if blocked: say('Локальний cooldown '+blocked)
            return
        summary=['Git ~'+quick(cwd)[:8],'runtime '+('active' if runtime.alive(state,pid) else 'idle'),f'черга {queued}',f'jobs {jobs}',
                 'діалог '+str(state.task(current)['conversation_id'] if current else '—'),project['name'],branch,label,info['last_model'] or '?','пріоритет '+info['preferred_agent'],
                 f"#{current} {state.task(current)['status']}" if current else 'новий діалог',
                 f'MCP {bridge}',f"завдання {info['task_elapsed']} с · спроба {info['attempt_elapsed']} с",'FULL ACCESS' if full else 'SAFE',
                 'автоочікування '+('так' if wait else 'ні'),'cooldown '+(blocked or 'немає')]
        active_step=state.one("""SELECT w.id,s.role,s.task,w.revisions FROM workflows w JOIN steps s ON s.workflow=w.id
            WHERE w.project_id=? AND w.state='running' ORDER BY s.id DESC LIMIT 1""",(pid,))
        if active_step:
            summary.append(f"workflow #{active_step[0]} · {active_step[1]} · завдання {active_step[2]} · ревізій {active_step[3]}")
        say(textwrap.fill(' · '.join(summary),width=max(20,shutil.get_terminal_size().columns-1)))

    say(f'ai-agent {__version__} · /help — довідка')
    status()
    if not current:
        items=discover(cwd,cfg,state=state,project_id=pid)
        if items: say(f'Знайдено сесій: {len(items)}. /sessions — вибрати або введіть завдання.')
    else:
        if renderer.mode(ui) in ('verbose','plain'): say('Поточне завдання: '+state.task(current)['prompt'][:160])
    try:
        while True:
            try:
                meter.refresh()
                for notice in meter.alerts(): print(renderer.style(notice,'warning',ui))
                renderer.idle(ui,meter,context_info)
                text=read_prompt(ui)
                cmd,_,arg=text.partition(' ')
                arg=arg.strip()
                if text in ('/quit','/exit','/detach','0'): return 0
                if cmd=='/help': say(HELP)
                elif cmd=='/status': status(True)
                elif cmd in ('/ui','/theme'):
                    if cmd=='/ui' and arg.startswith('previews '):
                        val=arg.split(None,1)[1].strip().lower()
                        if val not in ('on','off'): raise ValueError('/ui previews on|off')
                        renderer.preference(state.root,cfg,'show_previews',val=='on')
                        say(f"show_previews={ui['show_previews']}")
                        continue
                    key='mode' if cmd=='/ui' else 'theme'
                    if arg: renderer.preference(state.root,cfg,key,arg)
                    say(f"{key}={ui[key]} · активний режим {renderer.mode(ui)}")
                elif cmd=='/tools':
                    for r in state.all('''SELECT e.run_id,e.agent,e.tool,e.result,e.exit_code,e.resolution
                        FROM evidence e JOIN runs r ON r.id=e.run_id WHERE r.task_id=? ORDER BY e.id DESC LIMIT 100''',(current,)):
                        say(' · '.join(str(x) for x in r if x is not None))
                elif cmd in ('/pause','/stop'):
                    if not current: raise ValueError('Немає завдання')
                    runtime.control(state,current,cmd[1:])
                elif cmd=='/attach':
                    if arg not in ('','history','new'): raise ValueError('/attach [history|new]')
                    if current: runtime.follow(state,current,{'':None,'history':0,'new':'new'}[arg],interactive=True)
                elif cmd=='/jobs':
                    for r in state.all('SELECT id,state,task_id,exit_code FROM jobs WHERE project_id=? ORDER BY started DESC LIMIT 30',(pid,)):
                        say(dict(r))
                elif cmd=='/conversations':
                    for r in state.all('SELECT conversation_id,max(id) FROM tasks WHERE project_id=? GROUP BY conversation_id ORDER BY max(id) DESC LIMIT 30',(pid,)):
                        say(f'Діалог {r[0]} · /continue {r[1]}')
                elif cmd=='/memory':
                    from .memory import remember
                    from .schema import KINDS as BASE
                    KINDS=BASE+("dependency","resolved_issue")
                    action,_,body=arg.partition(' ')
                    if action=='archive':
                        state.write('UPDATE memory_items SET active=0 WHERE id=? AND project_id=?',(int(body),pid))
                    elif action in KINDS or action=='replace':
                        old=None
                        if action=='replace':
                            key,action,body=body.split(' ',2)
                            old=int(key)
                        if not body or action not in KINDS or not remember(state,pid,action,body,replaces=old):
                            raise ValueError('Перевірте тип і текст без секретів')
                    else:
                        say('Типи: '+', '.join(KINDS))
                        for row in state.all('SELECT id,category,trust,substr(content,1,140) FROM tagged WHERE project_id=? AND active ORDER BY id DESC LIMIT 20',(pid,)):
                            say(f'{row[0]} {row[1]} ({row[2]}) {row[3]}')
                elif cmd in ('/pipeline','/verify'):
                    workflow.launch(state,pid,cmd[1:],arg,args.max_revisions,full,True,require_mcp=cfg["require_mcp"])
                elif cmd in ('/workflow','/progress'):
                    words=arg.split(maxsplit=2)
                    if words and words[0] in ('status','pause','cancel','resume'):
                        if len(words)<2: raise ValueError('Вкажіть ID')
                        if words[0]!='status': workflow.control(state,pid,int(words[1]),words[0],words[2] if len(words)>2 else '')
                        workflow.show(state,pid,int(words[1]))
                    else: workflow.show(state,pid,int(arg) if arg else None)
                elif cmd=='/profile': say(workflow.profile(state,pid))
                elif cmd=='/review':
                    if not current: raise ValueError('Немає завдання')
                    current=runtime.review(state,current,cfg|{'full_access':full},interactive=True)
                elif cmd=='/file':
                    body=Path(arg).expanduser().read_bytes().decode('utf-8')
                    current=state.create(pid,body,current)
                    runtime.submit(state,current,cfg|{'routing_policy':cfg['routing_policy']|{'mode':'fixed'}} if active or args.primary or args.fallback else cfg,routes(),full,wait,seconds,interactive=True)
                elif cmd=='/settings':
                    say(f'Порядок {" → ".join(routes())}, очікування {seconds} с, бюджет ≈ {cfg["context_tokens"]} токенів, live_output={cfg["live_output"]}')
                elif cmd=='/agent':
                    if not arg: say(' → '.join(routes())); continue
                    if arg not in ('codex','agy','auto'): raise ValueError('/agent codex|agy|auto')
                    active=None if arg=='auto' else arg
                    status()
                elif cmd=='/model':
                    agy=routes()[0]=='agy'
                    key='selected_model' if agy else 'codex_model'
                    if not arg:
                        say('\n'.join(models_for(cfg,cwd,state.root)) if agy else cfg.get(key,'Codex · авто'))
                        continue
                    if arg=='auto': cfg.pop(key,None)
                    elif arg.startswith('-') or ' ' in arg: raise ValueError('Потрібен ID моделі')
                    elif agy and arg not in models_for(cfg,cwd,state.root): raise ValueError('Немає в agy models')
                    else: cfg[key]=arg
                    status()
                elif cmd=='/routing':
                    from .intelligent import explain, format_decision
                    if arg:
                        if arg not in ('fixed','adaptive'): raise ValueError('/routing [fixed|adaptive]')
                        if arg=='adaptive' and (active or args.primary or args.fallback):
                            raise ValueError('Спершу скасуйте явний вибір агента; --primary/--fallback мають пріоритет')
                        cfg['routing_policy']=cfg['routing_policy']|{'mode':arg}
                    for line in format_decision(explain(state,cfg,routes())): say(line)
                elif cmd in ('/quota','/usage'):
                    if arg not in ('','refresh','verbose','refresh verbose'): raise ValueError('/quota [refresh] [verbose]')
                    if 'refresh' in arg: meter.refresh_now()
                    if 'verbose' in arg:
                        quotas(state)
                        for line in meter.details(): say(line)
                    else:
                        from .quota_view import summary
                        for line in summary(meter,state): say(line)
                    if cmd=='/usage':
                        say(context_info())
                        if meter.sample: say(meter.sample)
                        turn=state.one('''SELECT detail FROM events WHERE run_id=(SELECT max(id) FROM runs
                             WHERE task_id=?) AND kind='ui.context_updated' ORDER BY id DESC LIMIT 1''',(current,))
                        if turn: say({k:v for k,v in json.loads(turn[0]).items() if k.endswith('_tokens')})
                elif cmd=='/mcp': say(f'MCP {mcp.PORT} · '+('зайнято' if mcp.port_busy() else 'вільно')); status()
                elif cmd in ('/tasks','/queue'):
                    for t in state.all('SELECT * FROM task_text WHERE project_id=? ORDER BY id DESC LIMIT 20',(pid,)):
                        if cmd=='/queue' and t['status'] not in runtime.ACTIVE: continue
                        say(f'#{t["id"]} [{t["status"]}] {t["prompt"][:120]}')
                elif cmd=='/search':
                    for k,r,b in search_memory(state,project,arg): say(f'{k} {r}: {b}')
                elif cmd=='/backup':
                    say(backup(state.db,private_dir(state.root/'backups')/f'console-{time.time_ns()}.db'))
                elif cmd in ('/checkpoint','/context','/logs'):
                    if not current: raise ValueError('Немає завдання')
                    if cmd=='/checkpoint':
                        state.checkpoint(current,None,'manual',snapshot(cwd))
                        state.event(current,None,'checkpoint_saved','manual')
                        say('Контрольну точку збережено')
                    elif cmd=='/context':
                        task=state.task(current)
                        extra=state.one('SELECT estimate,budget FROM context_usage WHERE task=?',(current,))
                        say(context_info())
                        say(f"Завдання {len(task['prompt'])} символів")
                        if extra: say(f"Останній додатковий контекст ≈ {extra[0]}/{extra[1]} токенів")
                        for row in state.all('SELECT * FROM sessions WHERE task_id=?',(current,)): say(row['agent']+' '+row['session_id'])
                    else:
                        for r in state.all('SELECT * FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 10',(current,)):
                            say(f"{r['agent']} {r['status']} · {r['log_dir']}\n{r['evidence'][-800:]}")
                else:
                    ack=args.ack_interrupted
                    if cmd=='/sessions':
                        from .history import VALIDATION_STATUSES
                        sub,_,rest=arg.partition(' ')
                        rest=rest.strip()
                        if sub=='previews':
                            if rest.lower() not in ('on','off'): raise ValueError('/sessions previews on|off')
                            renderer.preference(state.root,cfg,'show_previews',rest.lower()=='on')
                            say(f"show_previews={ui['show_previews']}")
                            continue
                        if sub=='show':
                            if not rest: raise ValueError('/sessions show UUID')
                            verified=discover(cwd,cfg,state=state,project_id=pid)
                            target=None
                            if rest.isdigit() and 1<=int(rest)<=len(verified):
                                target=verified[int(rest)-1]
                            else:
                                matches=[s for s in verified if s.sid==rest or s.sid.startswith(rest)]
                                if not matches:
                                    all_items=discover(cwd,cfg,state=state,project_id=pid,statuses='all')
                                    matches=[s for s in all_items if s.sid==rest or (len(rest)>=6 and s.sid.startswith(rest))]
                                if len(matches)>1: raise ValueError('Уточніть UUID сесії (знайдено кілька збігів)')
                                if matches: target=matches[0]
                            if not target: raise ValueError('Сесію не знайдено')
                            show_native_detail(target,ui)
                            continue
                        if sub in ('diag','diagnostics'):
                            diag_statuses=tuple(x for x in VALIDATION_STATUSES if x!='verified')
                            diag_items=discover(cwd,cfg,rest if rest in ('codex','agy') else None,
                                                state=state,project_id=pid,statuses=diag_statuses)
                            show_native(diag_items,ui,diagnostic=True)
                            continue
                        filter_agent=None; query=''; sort_by='time'; force_ref=False
                        if sub in ('codex','agy'): filter_agent=sub; query=rest
                        elif sub=='search':
                            if not rest: raise ValueError('/sessions search ТЕКСТ')
                            query=rest
                        elif sub=='sort':
                            if rest not in ('time','agent','dialog'): raise ValueError('/sessions sort time|agent|dialog')
                            sort_by=rest
                        elif sub=='refresh':
                            force_ref=True
                            if rest in ('codex','agy'): filter_agent=rest
                        elif sub:
                            raise ValueError('/sessions [codex|agy|search ТЕКСТ|sort time|agent|dialog|refresh|show UUID|diag|previews on|off]')
                        items=discover(cwd,cfg,filter_agent,state=state,project_id=pid,
                                       force_refresh=force_ref,search_query=query,sort_by=sort_by)
                        show_native(items,ui)
                        if not items: continue
                        index=input('Номер сесії (Enter — назад): ')
                        if not index.isdigit() or not 1<=int(index)<=len(items): continue
                        item=items[int(index)-1]
                        prompt=input('Завдання (Enter — продовжити): ') or 'Продовж незавершене завдання з цієї сесії, перевір фактичний стан.'
                        current=attach_native(state,project,item,prompt=prompt,cfg=cfg)
                        active=item.agent
                    elif cmd=='/new':
                        if not arg: current=None; say('Введіть нове завдання'); continue
                        current=create_task(state,project,arg,cfg)
                    elif not text or cmd in ('/continue','/resume'):
                        if arg:
                            t=state.task(int(arg))
                            if t['project_id']!=pid: raise ValueError('Інший проєкт')
                            current=t['id']
                        if not current: continue
                        t=state.task(current)
                        if t['status']=='done': say('Введіть уточнення для цієї сесії'); continue
                        if t['options'] and not json.loads(t['options'])['full']: full=False
                        if t['status'] in ('interrupted','uncertain') and not ack:
                            ack=input('Перевірте процеси та зовнішні дії. Введіть YES: ')=='YES'
                            if not ack: continue
                    elif text.startswith('/'): say('Невідома команда. /help'); continue
                    elif current and not fresh:
                        current=follow_up(state,project,text,cfg,current)
                    else: current=create_task(state,project,text,cfg)
                    runtime.submit(state,current,cfg|{'routing_policy':cfg['routing_policy']|{'mode':'fixed'}} if active or args.primary or args.fallback else cfg,routes(),full,wait,seconds,fresh,ack,resume=True,interactive=True)
                    fresh=False
                    status()
            except KeyboardInterrupt: say('Перегляд завершено. /status або /attach')
            except EOFError: return 0
            except (ValueError,RuntimeError,OSError,subprocess.SubprocessError) as exc: say(f'Помилка: {exc}')
    finally:
        getattr(meter,'close',lambda:None)()
