"""Detached, on-demand project worker. SQLite WAL is the private IPC mailbox."""
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import threading
from pathlib import Path

from .engine import load_config, run_task, recover_stale, say
from .processes import previous_group
from .scheduler import schedule,take,DEFERRED
from .events import clean, terminal
from .state import State, identity, private_dir, root_path

ACTIVE=('queued','running','retry_wait','handoff','paused_quota')


def alive(state, project):
    r=state.one('SELECT * FROM runtime_state WHERE project_id=?',(project,))
    return bool(r and r['identity'] and r['identity']!='zombie' and identity(r['pid'])==r['identity'])


def start(state, project, *, memory_profile=False):
    if alive(state,project): return
    env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(state.root),PYTHONDONTWRITEBYTECODE='1')
    env.pop('PYTHONPATH',None)
    source=Path(__file__).resolve().parents[1]
    argv=([sys.executable,'-B',str(source/'scripts/profile_runtime.py'),str(project)] if memory_profile
          else [sys.executable,'-m','orchestrator.runtime',str(project)])
    proc=subprocess.Popen(argv,
          cwd=Path(__file__).resolve().parents[1],env=env,start_new_session=True,
          stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    threading.Thread(target=proc.wait,daemon=True).start()
    for _ in range(100):
        if alive(state,project): return
        if proc.poll() is not None:
            if proc.returncode in (73,74,75,76):
                reason={73:'Інсталяція заблокована оновленням',
                        74:'Робоче дерево зайняте іншим процесом (flock)',
                        75:'Група процесів попереднього запуску ще активна',
                        76:'Не вдалося перевірити запис попереднього запуску'}[proc.returncode]
                raise RuntimeError(reason+'. Перевірте ai-agent queue. Після усунення причини — ai-agent runtime start.')
            if proc.returncode: raise RuntimeError('Runtime зайнятий або недоступний. Перевірте проєкт та інсталяцію.')
            return
        time.sleep(.05)
    raise RuntimeError('Тайм-аут запуску runtime')


def control(state, tid, action):
    if action not in ('pause','stop'): raise ValueError('Невідома дія')
    wf=state.one('SELECT s.workflow,t.project_id FROM steps s JOIN tasks t ON t.id=s.task WHERE s.task=?',(tid,))
    if wf:
        from .workflow import control as workflow_control
        return workflow_control(state,wf[1],wf[0],'cancel' if action=='stop' else action)
    with state.db:
        state.db.execute('BEGIN IMMEDIATE')
        t=state.task(tid)
        if t['status'] in ('paused','interrupted','uncertain') and action=='stop':
            state.db.execute("UPDATE tasks SET status='cancelled',result=2,updated=?,reason='ручне скасування' WHERE id=?",
                             (time.time(),tid))
        elif t['status'] in ('queued','pending','paused_quota','retry_wait'):
            state.db.execute('UPDATE tasks SET status=?,result=2,updated=?,reason=? WHERE id=?',
                             ('paused' if action=='pause' else 'cancelled',time.time(),action,tid))
        elif t['status'] in ACTIVE:
            state.db.execute('UPDATE tasks SET control=? WHERE id=?',(action,tid))
        else: raise ValueError('Завдання не активне')


def submit(state,tid,cfg,order,full,wait,seconds,fresh=False,ack=False,detach=False,resume=False,interactive=False):
    options=dict(order=order,full=full,auto_wait=wait,wait_seconds=seconds,fresh=fresh,ack_interrupted=ack)
    options['settings']={k:cfg[k] for k in ('selected_model','codex_model','review','review_files','routing_policy') if k in cfg}
    if cfg.get('require_mcp'): options['settings']['require_mcp']=True
    payload=json.dumps(options)
    if len(payload)>4096: raise ValueError('Завеликий запит IPC')
    with state.db:
        state.db.execute('BEGIN IMMEDIATE')
        t=state.task(tid)
        pid=t['project_id']
        if resume and state.one('SELECT 1 FROM steps WHERE task=?',(tid,)):
            raise ValueError('Використайте workflow resume для активного workflow')
        if t['status']=='pending' or resume and t['status'] not in ('running','queued','handoff','retry_wait','done','cancelled'):
            if t['status'] in ('uncertain','interrupted') and not ack:
                raise ValueError('Перевірте наслідки та використайте --ack-interrupted')
            if t['options'] and json.loads(t['options']).get('settings',{}).get('review'):
                raise ValueError('Для повторного review явно виберіть початкове завдання')
            if json.loads(t['options'] or '{}').get('settings',{}).get('require_mcp'):
                options['settings']['require_mcp']=True
                payload=json.dumps(options)
            if t['status']!='paused_quota' or t['result'] is not None:
                schedule(state.db,tid,cfg,seconds,cfg.get('priority',0),manual=resume and t['status']!='pending')
                state.db.execute("""UPDATE tasks SET options=?,control=NULL,result=NULL,status='queued',
                    updated=?,reason='запит користувача' WHERE id=?""",(payload,time.time(),tid))
    if state.task(tid)['result'] is None: start(state,pid)
    if detach:
        say(f'Завдання #{tid} · ai-agent attach {tid}')
        return 0
    return follow(state,tid,interactive=interactive)


def handoff(state,pid,tid,cfg,target):
    """Transfer only a successful, explicitly unfinished turn at a clean boundary."""
    from .gitstate import snapshot
    from .history import revalidate_project_history, verify_native_resume, quarantine_native_session
    from .memory import sensitive
    task=state.task(tid)
    if task['project_id']!=pid or target not in cfg['agents'] or cfg['preflight']:
        raise ValueError('Невідповідний проєкт, маршрут або активні preflight')
    revalidate_project_history(state,pid,task['path'],cfg)
    last_pre=state.one('''SELECT r.agent,ns.session_id FROM runs r
        LEFT JOIN native_sessions ns ON ns.id=r.native_id
        WHERE r.task_id=? ORDER BY r.id DESC LIMIT 1''',(tid,))
    if last_pre and last_pre['session_id']:
        ok_h,vh_status,vh_reason,_=verify_native_resume(state,pid,task['path'],cfg,last_pre['agent'],last_pre['session_id'])
        if not ok_h:
            quarantine_native_session(state,pid,last_pre['agent'],last_pre['session_id'],vh_status,vh_reason)
            raise ValueError(f'Нативна сесія джерела стала непридатною для передачі: {vh_status} ({vh_reason})')
    snap=snapshot(task['path'])
    db=state.db
    with db:
        db.execute('BEGIN IMMEDIATE')
        t=state.task(tid)
        last=state.one('SELECT * FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1',(tid,))
        if (not last or t['status']!='needs_review' or t['result']!=2 or last['agent']==target
                or last['status']!='success' or last['returncode']!=0 or not last['native_id']
                or not last['response'].strip().endswith('ORCHESTRATOR_STATUS: CONTINUE')
                or sensitive(t['prompt']) or sensitive(last['response']) or snap['incomplete']
                or state.one('SELECT 1 FROM steps WHERE task=?',(tid,))
                or state.one("SELECT 1 FROM tasks WHERE project_id=? AND status IN ('running','queued','handoff','uncertain','interrupted','retry_wait','paused_quota')",(pid,))
                or state.one("SELECT 1 FROM jobs WHERE project_id=? AND state NOT IN ('completed','failed')",(pid,))
                or state.one("""SELECT 1 FROM evidence e JOIN runs r ON e.run_id=r.id WHERE task_id=?
                    AND resolution IN ('unknown_outcome','unresolved')""",(tid,))):
            raise ValueError('Немає безпечної межі передачі')
        after=state.one("SELECT snapshot FROM checkpoints WHERE run_id=? AND phase='after'",(last['id'],))
        if not after or json.loads(after[0])!=snap: raise ValueError('Зміни після завершення агента')
        full=bool(last['full_access'] and cfg['full_access'])
        from .adapters import restricted
        if not full and not restricted(target,cfg['agents'][target]): raise ValueError('SAFE недоступний')
        opts=dict(order=[target],full=full,auto_wait=False,wait_seconds=0,fresh=True,
                  ack_interrupted=False,settings=json.loads(t['options'] or '{}').get('settings',{}),boundary=snap['fingerprint'])
        db.execute("INSERT INTO checkpoints(task_id,run_id,phase,created,snapshot) VALUES(?,?,'handoff',?,?)",
                   (tid,last['id'],time.time(),json.dumps(snap)))
        schedule(db,tid,cfg,0,manual='handoff')
        db.execute("UPDATE tasks SET status='queued',result=NULL,control=NULL,reason=?,options=?,updated=? WHERE id=?",
                   ('manual handoff '+target,json.dumps(opts),time.time(),tid))
    start(state,pid)
    return follow(state,tid)


def review(state,tid,cfg,interactive=False):
    task=state.task(tid)
    if task['status']!='done': raise ValueError('Review доступний для виконаного завдання')
    last=state.one('SELECT agent FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1',(tid,))
    if not last: raise ValueError('Немає виконавця')
    if json.loads(task['options'] or '{}').get('settings',{}).get('review'):
        raise ValueError('Повторне review не запускається')
    from .workflow import routes,independence
    authors={row[0] for row in state.all('SELECT DISTINCT agent FROM runs WHERE task_id=?',(tid,))}
    order=routes(cfg,'review',authors)
    if not order: raise ValueError('Немає доступного ревізора за політикою Review')
    agent=order[0]
    label=independence(authors,agent)
    say(f'{label} · {agent}')
    prompt=(label+' завдання #'+str(tid)+'. Лише читання. Перевір Git diff, архітектуру, '
            'безпеку, помилки і результати тестів. Не змінюй файли. Наведи висновки окремо.')
    review_id=state.create(task['project_id'],prompt,tid,generated=True)
    access=cfg['full_access'] and json.loads(task['options'] or '{}').get('full') is True
    submit(state,review_id,cfg|{'review':True,'review_files':access},[agent],False,False,0,True,interactive=interactive)
    return review_id


def follow(state,tid,after=None,watch=True,interactive=False):
    from .renderer import Renderer
    with Renderer(state,tid,watch) as display:
        return _follow(state,tid,after,watch,interactive,display)


def _follow(state,tid,after,watch,interactive,display):
    if not hasattr(state,'viewed'): state.viewed={}
    if after is None: after=state.viewed.get(tid,0) if interactive else 0
    if after=='new':
        after=state.one('SELECT coalesce(max(id),0) FROM events WHERE task_id=?',(tid,))[0]
        if interactive: state.viewed[tid]=after
    last=time.monotonic()
    delay=.08
    attached=time.time()
    while True:
        t=state.one('SELECT status,result,project_id FROM tasks WHERE id=?',(tid,))
        events=state.page('events',tid,after)
        for row in events:
            after=row['id']
            display.event(row)
            if interactive: state.viewed[tid]=after
            if row['kind']=='detach' and row['created']>=attached: return 0
        if watch and t['result'] is None: display.tick()
        if len(events)==50 or events and t['result'] is not None: continue
        waiting=t['status']=='paused_quota' and state.one(
            'SELECT 1 FROM schedule WHERE task=? AND next_retry_at>?',(tid,time.time()))
        if interactive and (waiting or t['status']=='queued' and state.one(
            "SELECT 1 FROM tasks WHERE project_id=? AND status IN ('running','paused_quota','retry_wait') AND id<>?",
            (t['project_id'],tid))) and t['result'] is None:
            display.clear()
            say('Runtime продовжує роботу. /attach для перегляду')
            return 2
        if not watch or t['result'] is not None: return t['result'] or 0
        if not alive(state,t['project_id']):
            if state.task(tid)['result'] is not None: continue
            display.clear()
            say('Runtime зупинений. Перевірте status та runtime start.')
            return 2
        if events: last=time.monotonic()
        if display.mode=='plain' and sys.stdout.isatty() and time.monotonic()-last>60:
            say(f"#{tid} · {t['status']}")
            last=time.monotonic()
        time.sleep(delay)
        delay=.08 if events else min(.65,delay*1.5)


class Output:
    def __init__(self,state,tid):
        self.state,self.tid=state,tid
    run=None
    def ui_event(self,kind,text,**fields):
        detail=dict(text=terminal(clean(text)),
                    severity='error' if kind in ('system_error','tool_failed') else 'warning' if kind=='system_warning' else 'info')
        detail.update({k:terminal(clean(v))[:160] if isinstance(v,str) else v for k,v in fields.items()})
        self.state.event(self.tid,self.run,'ui.'+kind,json.dumps(detail,ensure_ascii=False))
    def write(self,text):
        if text.strip(): self.ui_event('system_info',text)
        return len(text)
    def flush(self): pass
    def isatty(self): return False


def work(state,pid, *, observer=None):
    db=state.db
    recover_stale(state,pid)
    with db:
        db.execute("UPDATE jobs SET state='uncertain',reason='runtime втрачено' WHERE project_id=? AND state IN ('prepared','starting','running')",(pid,))
        db.execute("""UPDATE tasks SET result=2, status=CASE WHEN status='handoff'
            THEN 'interrupted' ELSE status END WHERE project_id=? AND result IS NULL
            AND status NOT IN ('pending','queued','paused_quota','retry_wait')""",(pid,))
    from .workflow import pump,verify,VERIFY
    from .performance import IdleCache
    idle_cache=IdleCache()
    state.idle_cache=idle_cache
    while True:
        if observer is not None: observer(state)
        pump(state,pid,load_config(state.root))
        task,delay=take(state,pid)
        if not task:
            if not delay: return
            idle_cache.idle(db)
            time.sleep(delay)
            continue
        idle_cache.active()
        tid=task['id']
        with contextlib.redirect_stdout(Output(state,tid)):
            try:
                cfg=load_config(state.root)
                options=json.loads(task['options'])
                settings=options.pop('settings')
                boundary=options.pop('boundary',None)
                if boundary:
                    from .gitstate import snapshot
                    current=snapshot(state.task(tid)['path'])
                    if current['incomplete'] or current['fingerprint']!=boundary or cfg['preflight']:
                        raise ValueError('Стан передачі змінився')
                if settings.get('require_mcp',True) is not True: raise ValueError('IPC require_mcp')
                if settings.keys()-{'require_mcp','selected_model','codex_model','review','review_files','routing_policy'}: raise ValueError('IPC settings')
                from .intelligent import validate_policy
                settings['routing_policy']=validate_policy(settings.get('routing_policy',{}))
                step=state.one('SELECT * FROM steps WHERE task=?',(tid,))
                if settings.get('review'):
                    options.update(full=False)
                    if not step:
                        options.update(auto_wait=False)
                        cfg.update(max_attempts=1)
                    if cfg['full_access'] and settings.get('review_files') is True: cfg['inspection']='review'
                if not isinstance(options.get('order'),list) or not options['order'] or set(options['order'])-{'codex','agy'}:
                    raise ValueError('IPC order')
                if any(type(options.get(k)) is not bool for k in ('full','auto_wait','fresh','ack_interrupted')):
                    raise ValueError('IPC flags')
                if step and step['role']=='review' and step['prior']:
                    from .workflow import routes,contributors,policy_for
                    wid=step['workflow']
                    allowed=routes(policy_for(state,wid,cfg),'review',contributors(state,wid))
                    if set(options['order'])-set(allowed):
                        state.task_status(tid,'needs_review')
                        raise ValueError('Недоступний незалежний ревізор')
                    from .gitstate import snapshot
                    prior=state.one('SELECT fingerprint FROM checks WHERE step=? ORDER BY id DESC LIMIT 1',(step['prior'],))
                    snap=snapshot(state.task(tid)['path'])
                    if not prior or snap['incomplete'] or snap['fingerprint']!=prior[0]:
                        state.task_status(tid,'needs_review')
                        raise ValueError('Код змінився після перевірки')
                if step and step['role'] in ('plan','review'):
                    cfg['inspection']='inspect' if step['role']=='plan' else 'review'
                    options['full']=False
                if step and step['role'] in VERIFY:
                    code=verify(state,step,cfg)
                else:
                    code=run_task(state,tid,cfg|settings,**options)
            except (Exception,KeyboardInterrupt) as exc:
                say('Зупинка: '+str(exc),'system_error')
                code=130 if isinstance(exc,KeyboardInterrupt) else 1
                recover_stale(state,pid)
            if code==DEFERRED: continue
            with db:
                db.execute("""UPDATE tasks SET result=?,updated=?,status=CASE
                    WHEN status IN ('running','handoff','retry_wait') THEN 'interrupted'
                    ELSE status END WHERE id=?""",(code,time.time(),tid))


def main(project, *, observer=None):
    os.umask(0o077)
    root=root_path()
    with (root/'run.lock').open('a') as install, contextlib.closing(State(root)) as state:
        try: fcntl.flock(install,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError: return 73
        path=state.one('SELECT path FROM projects WHERE id=?',(project,))[0]
        st=os.stat(path)
        locks=private_dir(Path.home()/'.cache/ai-orchestrator/worktrees')
        with (locks/f'{st.st_dev}-{st.st_ino}').open('a+') as owner:
            try: fcntl.flock(owner,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                # Another client can win the same startup race.
                for _ in range(20):
                    if alive(state,project): return
                    time.sleep(.05)
                return 74
            try:
                if previous_group(owner): return 75
            except (OSError,ValueError):
                return 76
            state.lock_fds=(owner.fileno(),)
            state.write('INSERT OR REPLACE INTO runtime_state VALUES(?,?,?,0,?)',
                        (project,os.getpid(),identity(os.getpid()),time.time()))
            state.interrupted=False
            def interrupt(*_): state.interrupted=True
            signal.signal(signal.SIGTERM,interrupt)
            signal.signal(signal.SIGINT,interrupt)
            signal.signal(signal.SIGHUP,signal.SIG_IGN)
            try:
                work(state,project,observer=observer)
                if observer is not None: observer(state,final=True)
            finally:
                state.write('DELETE FROM runtime_state WHERE project_id=? AND pid=?',(project,os.getpid()))


if __name__=='__main__':
    sys.exit(main(int(sys.argv[1])))
