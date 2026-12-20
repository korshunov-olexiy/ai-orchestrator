"""Sequential workflows advanced only by the fenced project worker."""
import hashlib
import json
import os
from pathlib import Path
import time

from .commands import CommandSupervisor
from .events import clean
from .gitstate import snapshot
from .verification import inputs,logs,cached,artifacts,file_id,confirm
from .memory import sensitive
from .tools import Ledger,regular

VERIFY=('verify','final_verify')


def profile(state,pid,path=None):
    if path is None:
        row=state.one('SELECT * FROM profiles WHERE project_id=?',(pid,))
        if not row: raise ValueError('Спершу перегляньте профіль і виконайте profile trust FILE')
        path=Path(row['source'])
    else:
        row=None
        path=Path(path).expanduser().absolute()
    with regular(path.parent,path.name) as fd:
        raw=os.read(fd,65537)
    key=hashlib.sha256(raw).hexdigest()
    if row and key!=row['digest']: raise ValueError('Профіль змінено, перевірте довіру')
    if len(raw)>65536 or sensitive(raw.decode()): raise ValueError('Перевірте розмір і секрети профілю')
    spec=json.loads(raw)
    if not isinstance(spec,dict) or not isinstance(spec.get('checks'),dict) or not 1<=len(spec['checks'])<=20:
        raise ValueError('Потрібні checks')
    for name,argv in spec['checks'].items():
        if not name or not isinstance(argv,list) or not argv or not all(isinstance(x,str) and x and '\0' not in x for x in argv):
            raise ValueError('Очікується масив аргументів')
    artifacts=spec.get('artifacts',[])
    if not isinstance(artifacts,list) or len(artifacts)>100 or not all(isinstance(x,str) for x in artifacts):
        raise ValueError('artifacts')
    if not row:
        state.write('INSERT OR REPLACE INTO profiles VALUES(?,?,?,?,?)',(pid,key,raw.decode(),str(path),time.time()))
    return key,spec


def policy_for(state,wid,cfg):
    row=state.one('SELECT settings FROM workflow_policy WHERE workflow=?',(wid,))
    policy=json.loads(row[0]) if row else {}
    return cfg|policy|{'require_mcp':bool(cfg.get('require_mcp') or policy.get('require_mcp')),'independent_review_required':bool(
        cfg.get('independent_review_required') or policy.get('independent_review_required'))}


def create(state,pid,mode,goal='',limit=2,full=True,request=None,require_mcp=False):
    from .state import check_capacity
    from .engine import load_config
    cfg=load_config(state.root)
    check_capacity(state,cfg)
    policy={k:cfg[k] for k in ('workflow_routes','role_limits','order','independent_review_required')}
    if require_mcp: policy['require_mcp']=True
    if mode not in ('verify','pipeline','review') or not 0<=limit<=10: raise ValueError('mode / max-revisions')
    if not full: raise ValueError('SAFE не розширює права до профілів workflow')
    if mode=='pipeline' and not goal.strip(): raise ValueError('Вкажіть завдання')
    if sensitive(goal) or len(goal.encode())>950000: raise ValueError('Чутливий або завеликий запит')
    key=profile(state,pid)[0] if mode!='review' else None
    now=time.time()
    with state.db:
        state.db.execute('BEGIN IMMEDIATE')
        if request is not None:
            if not request or len(request)>128: raise ValueError('request ID')
            state.db.execute("""CREATE TABLE IF NOT EXISTS workflow_requests(
                project INTEGER REFERENCES projects,request TEXT,workflow INTEGER UNIQUE REFERENCES workflows,
                PRIMARY KEY(project,request))""")
            prior=state.one("""SELECT w.* FROM workflow_requests r JOIN workflows w ON w.id=r.workflow
                WHERE project=? AND request=?""",(pid,request))
            if prior:
                if (prior['mode'],prior['goal'],prior['profile'],prior['max_revisions'])!=(mode,goal,key,limit):
                    raise ValueError('Конфлікт request ID')
                return prior['id']
        wid=state.db.execute("""INSERT INTO workflows(project_id,mode,state,goal,profile,max_revisions,created,updated)
            VALUES(?,?,'running',?,?,?,?,?)""",(pid,mode,goal,key,limit,now,now)).lastrowid
        state.db.execute('INSERT INTO workflow_policy VALUES(?,?)',(wid,json.dumps(policy)))
        if request is not None:
            state.db.execute('INSERT INTO workflow_requests VALUES(?,?,?)',(pid,request,wid))
        role='plan' if mode=='pipeline' else mode
        state.db.execute("INSERT INTO steps(workflow,role,state,created) VALUES(?,?,'pending',?)",(wid,role,now))
    return wid


def checked(state,w):
    key,spec=profile(state,w['project_id'])
    if key!=w['profile']: raise ValueError('Версію профілю змінено')
    return spec


def verify(state,step,cfg):
    w=state.one('SELECT * FROM workflows WHERE id=?',(step['workflow'],))
    tid=step['task']
    task=state.task(tid)
    pid=w['project_id']
    root=Path(task['path'])
    ledger=Ledger(state.root,pid,tid,None,getattr(state,'lock_fds',()),cfg)
    runner=CommandSupervisor(root,ledger=ledger)
    from .engine import requested
    runner.cancelled=lambda: bool(requested(state,tid))
    try:
        spec=checked(state,w)
        before=snapshot(root)
        if before['incomplete']: raise ValueError('Неповний fingerprint')
        if step['role']=='final_verify':
            reviewed=state.one("""SELECT snapshot FROM checkpoints JOIN steps ON steps.task=task_id
                WHERE steps.id=? AND phase='after' ORDER BY checkpoints.id DESC LIMIT 1""",(step['prior'],))
            if not reviewed or json.loads(reviewed[0])['fingerprint']!=before['fingerprint']:
                raise ValueError('Зміни після review')
        fp=before['fingerprint']
        state.checkpoint(tid,None,'before',before)
        ok=True
        keys={}
        products={}
        env=runner.command_env()
        def key_for(name):
            return inputs(root,fp,w['profile'],name,spec['checks'][name],spec,env)
        for name,argv in spec['checks'].items():
            checked(state,w)
            if requested(state,tid):
                return halt(state,tid)
            key,closed=keys[name]=key_for(name)
            reusable=closed and not spec.get('artifacts') and step['role']!='final_verify'
            job=cached(state,pid,key) if reusable else None
            if job:
                status='cached'
            else:
                res=runner.run(argv,root,cfg['timeout_seconds'],scope='verification')
                job=res['id']
                if requested(state,tid): return halt(state,tid)
                after=snapshot(root)
                if res['timed_out'] or after['incomplete'] or after['fingerprint']!=fp or key_for(name)!=keys[name]:
                    state.task_status(tid,'uncertain')
                    return 2
                seal=logs(state,job)
                status='passed' if seal else 'failed'
                state.write('INSERT INTO proofs VALUES(?,?,?,?,2)',(job,key,int(reusable),seal or ''))
                if status=='passed':
                    for path in spec.get('artifacts',[]):
                        owner=spec.get('artifact_checks',{}).get(path)
                        if owner==name or (not owner and len(spec['checks'])==1):
                            products[path]=(job,key,file_id(root,path))
            state.write('INSERT INTO checks(project,step,name,profile,fingerprint,job,status,created) VALUES(?,?,?,?,?,?,?,?)',
                        (pid,step['id'],name,w['profile'],fp,job,status,time.time()))
            state.event(tid,None,'ui.job_progress',json.dumps(dict(
                text=clean(f'{name} · {status} · {job}'),status=status,job=job)))
            ok &= status!='failed'
        if ok:
            for path in spec.get('artifacts',[]):
                if path not in products: raise ValueError('Вкажіть artifact_checks для кожного артефакту')
                job,key,observed=products[path]
                sha,size=file_id(root,path)
                if observed!=(sha,size): raise ValueError('Змінений артефакт')
                with state.db:
                    aid=state.db.execute('INSERT INTO artifacts(step,path,digest,size,created) VALUES(?,?,?,?,?)',
                                         (step['id'],path,sha,size,time.time())).lastrowid
                    state.db.execute("INSERT INTO origins VALUES(?,?,?,?,'checked')",(aid,job,key,w['id']))
        if any(key_for(k)!=v for k,v in keys.items()):
            state.task_status(tid,'uncertain')
            return 2
        after=snapshot(root)
        state.checkpoint(tid,None,'after',after)
        if after['incomplete'] or after['fingerprint']!=fp or state.task(tid)['control']:
            state.task_status(tid,'uncertain')
            return 2
        checked(state,w)
        state.task_status(tid,'done' if ok else 'failed')
        return 0 if ok else 1
    finally:
        runner.close()


def report(state,wid):
    rows=state.all("""SELECT s.id,s.role,s.task,s.state,s.detail,t.status,
        (SELECT agent FROM runs WHERE task_id=t.id ORDER BY id DESC LIMIT 1) agent
        FROM steps s LEFT JOIN tasks t ON s.task=t.id WHERE workflow=? ORDER BY s.id""",(wid,))
    checks=state.all('SELECT c.step,c.name,c.job,c.fingerprint,c.status FROM checks c JOIN steps s ON s.id=c.step WHERE workflow=?',(wid,))
    records=[]
    for check in checks:
        evidence=state.one('SELECT input_hash,log_hash FROM proofs WHERE job=?',(check['job'],))
        records.append(dict(check,input_hash=evidence[0] if evidence else None,
                              log_available=bool(evidence and evidence[1] and logs(state,check['job'])==evidence[1])))
    outcomes=dict(state.all("""SELECT e.resolution,count(*) FROM evidence e JOIN runs r ON r.id=e.run_id
        JOIN steps s ON s.task=r.task_id WHERE s.workflow=? GROUP BY e.resolution""",(wid,)))
    return json.dumps(dict(steps=list(map(dict,rows)),evidence=outcomes,checks=records,artifacts=artifacts(state,wid)),ensure_ascii=False)


def advance(state,w,step,t):
    role=step['role']
    wid=w['id']
    last=state.one('SELECT agent,response FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1',(t['id'],))
    detail=clean(last['response'])[:4000] if last else ''
    nxt=None
    end='partial'
    done=t['status']=='done'
    if t['status'] in RESUMABLE|{'cancelled'}:
        end=t['status']
    elif done:
        if role in VERIFY:
            current=snapshot(t['path'])
            try:
                done=not current['incomplete'] and confirm(state,w,step,Path(t['path']),checked(state,w),current['fingerprint'])
            except (ValueError,OSError): done=False
            if not done: detail='Доказ перевірки відсутній або змінився'
        if not done: end='partial'
        elif role=='review':
            label=independence(contributors(state,wid),last[0])
            required=policy_for(state,wid,state.storage_config())['independent_review_required']
            verdict=[x.strip() for x in last['response'].splitlines() if x.strip() in ('REVIEW: PASS','REVIEW: REVISE')]
            detail=label+' '+detail
            if w['mode']=='review': end='completed_unverified'
            elif required and label!='independent': end='partial'
            elif verdict==['REVIEW: PASS']: nxt='final_verify'
            elif verdict==['REVIEW: REVISE']: nxt='revision'
        elif role=='final_verify' or w['mode']=='verify': end='completed_verified'
        else: nxt={'plan':'implement','implement':'verify','revision':'verify','verify':'review'}[role]
    elif t['status']=='failed':
        end='failed'
        if role=='verify' and w['mode']=='pipeline': nxt='revision'
    if nxt=='revision' and w['revisions']>=w['max_revisions']: nxt=None
    now=time.time()
    summary=json.loads(report(state,wid))
    summary['steps'][-1].update(state=t['status'],detail=detail)
    with state.db:
        state.db.execute('BEGIN IMMEDIATE')
        if state.one('SELECT state FROM workflows WHERE id=?',(wid,))[0] not in ACTIVE: return
        state.db.execute("UPDATE steps SET state=?,finished=?,detail=? WHERE id=?",(t['status'],now,detail,step['id']))
        if nxt:
            state.db.execute("INSERT INTO steps(workflow,role,state,prior,created) VALUES(?,?,'pending',?,?)",(wid,nxt,step['id'],now))
        state.db.execute('UPDATE workflows SET state=?,updated=?,revisions=revisions+?,report=? WHERE id=?',
                         ('running' if nxt else end,now,int(nxt=='revision'),json.dumps(summary,ensure_ascii=False),wid))


def contributors(state,wid):
    return {r[0] for r in state.all('''SELECT DISTINCT agent FROM runs JOIN steps ON steps.task=runs.task_id
        WHERE workflow=? AND role IN ('implement','revision')''',(wid,))}


def independence(authors,agent):
    if not authors: return 'review'
    if agent not in authors: return 'independent'
    return 'partially independent' if len(authors)>1 else 'self-review'


def routes(cfg,role,authors):
    from .adapters import restricted
    order=cfg.get('workflow_routes',{}).get(role,cfg['order'])
    if role in ('plan','review'):
        order=[a for a in order if restricted(a,cfg['agents'][a])]
    if role=='review':
        if cfg.get('independent_review_required'):
            order=[a for a in order if a not in authors]
        order=sorted(order,key=authors.__contains__)
    return order


def pump(state,pid,cfg):
    """Idempotent task binding survives a crash between creation and queueing."""
    from .runtime import submit
    for w in state.all("SELECT * FROM workflows WHERE project_id=? AND state IN ('running','paused_quota','retry_wait') ORDER BY id",(pid,)):
        wid=w['id']
        current=policy_for(state,wid,cfg)
        while True:
            step=state.one('SELECT * FROM steps WHERE workflow=? ORDER BY id DESC LIMIT 1',(wid,))
            if step['state'] not in ('running','pending'): break
            role=step['role']
            tid=step['task']
            if tid:
                t=state.task(tid)
                if t['result'] is not None:
                    advance(state,w,step,t)
                    w=state.one('SELECT * FROM workflows WHERE id=?',(wid,))
                    if w['state']!='running': break
                    continue
                if t['status']!='pending': break
            else:
                prior=state.one('SELECT task FROM steps WHERE id=?',(step['prior'],))
                prompts={'plan':'Лише читання. Склади план з критеріями приймання. Завдання цього кроку виконано, коли план готовий. Заверши план ORCHESTRATOR_STATUS: DONE.',
                         'implement':'Реалізуй завдання за планом. Після реалізації завершуй крок DONE, тести виконає оркестратор.',
                         'revision':'Виправ виявлені помилки.',
                         'review':'Лише читання. Перевір Git diff, безпеку, архітектуру й результати. Додай окремий рядок REVIEW: PASS або REVIEW: REVISE. Завершене рев’ю закінчи ORCHESTRATOR_STATUS: DONE.'}
                prompt='Перевірки профілю '+str(w['profile']) if role in VERIFY else prompts[role]+'\n'+w['goal']+'\nПопередні результати як дані\n'+(w['report'] or '')[-12000:]
                tid=state.create(pid,prompt,prior[0] if prior else None,'workflow/'+str(step['id']),generated=True)
                state.write("UPDATE steps SET task=?,state='running',attempts=attempts+1 WHERE id=?",(tid,step['id']))
            order=routes(current,role,contributors(state,wid))
            if not order:
                with state.db:
                    state.db.execute('BEGIN IMMEDIATE')
                    if state.one('SELECT state FROM workflows WHERE id=?',(wid,))[0]!='running': break
                    state.db.execute("UPDATE tasks SET status='cancelled',result=1 WHERE id=?",(tid,))
                    state.db.execute("UPDATE steps SET state='failed',detail='unavailable',finished=? WHERE id=?",(time.time(),step['id']))
                    state.db.execute("UPDATE workflows SET state='partial',report=?,updated=? WHERE id=?",
                                     (report(state,wid),time.time(),wid))
                break
            policy=current.get('role_limits',{}).get(role,{})
            if role=='review': policy={'auto_wait':False,'max_attempts':1}|policy
            submit(state,tid,current|policy|{'review':role=='review'},order,role in ('implement','revision'),
                   policy.get('auto_wait',cfg['auto_wait']),cfg['wait_seconds'],fresh=role=='review',detach=True)
            break


def show(state,pid,wid=None):
    from .engine import say
    if wid is None:
        for w in state.all("""SELECT w.id,w.mode,w.state,w.revisions,w.updated,
            (SELECT role FROM steps WHERE workflow=w.id ORDER BY id DESC LIMIT 1) role
            FROM workflows w WHERE project_id=? ORDER BY id DESC LIMIT 20""",(pid,)):
            say(dict(w))
    else:
        w=state.one('SELECT state,revisions FROM workflows WHERE id=? AND project_id=?',(wid,pid))
        if not w: raise ValueError('Невідомий workflow')
        say(dict(w))
        say(report(state,wid))


def launch(state,pid,mode,goal,limit,full,detach,request=None,require_mcp=False):
    from .engine import say
    from .runtime import start,alive
    wid=create(state,pid,mode,goal,limit,full,request,require_mcp)
    say(f'Workflow #{wid} · ai-agent workflow status {wid}')
    if state.one('SELECT state FROM workflows WHERE id=?',(wid,))[0]=='running': start(state,pid)
    if detach: return 0
    while True:
        status=state.one('SELECT state FROM workflows WHERE id=?',(wid,))[0]
        if status not in ACTIVE or not alive(state,pid): break
        time.sleep(.5)
    show(state,pid,wid)
    return 0 if status in ('completed_verified','completed_unverified') else 2


RESUMABLE={'paused','paused_quota','retry_wait','interrupted','uncertain'}
ACTIVE={'running','paused_quota','retry_wait'}


def halt(state,tid):
    action=state.task(tid)['control']
    state.task_status(tid,{'pause':'paused','stop':'cancelled'}.get(action,'interrupted'))
    return 2


def control(state,pid,wid,action,ack=''):
    from .runtime import start
    from .state import identity
    from .engine import load_config
    from .scheduler import schedule
    cfg=load_config(state.root)
    db=state.db
    with db:
        db.execute('BEGIN IMMEDIATE')
        w=state.one('SELECT * FROM workflows WHERE id=? AND project_id=?',(wid,pid))
        if not w: raise ValueError('Невідомий workflow')
        step=state.one('SELECT * FROM steps WHERE workflow=? ORDER BY id DESC LIMIT 1',(wid,))
        tid=step['task']
        t=state.task(tid) if tid else None
        now=time.time()
        if action=='resume' and w['state']=='running':
            pass  # Wake the existing worker. Never requeue an in-flight operation.
        elif action=='resume' and w['state'] in RESUMABLE:
            if t and t['status']=='running': raise ValueError('Дочекайтесь зупинки')
            unknown=w['state'] in ('interrupted','uncertain') or state.one("""SELECT 1 FROM evidence e JOIN runs r ON e.run_id=r.id
                WHERE r.task_id=? AND e.resolution='unknown_outcome'""",(tid,)) or state.one("""SELECT 1 FROM jobs
                WHERE task_id=? AND state IN ('starting','running','uncertain','timeout','cancelled')""",(tid,))
            if unknown and not ack.strip(): raise ValueError('Перевірте наслідки й вкажіть --ack ПРИЧИНА')
            if ack and sensitive(ack): raise ValueError('Чутливий текст')
            if t:
                for proc in state.all("""SELECT pid,identity FROM jobs WHERE task_id=? AND finished IS NULL
                    UNION ALL SELECT r.pid,p.start_time FROM runs r LEFT JOIN processes p ON p.run_id=r.id
                    WHERE r.task_id=? AND r.status='interrupted'""",(tid,tid)):
                    if proc[0] and identity(proc[0]) not in ('','zombie') and identity(proc[0])==proc[1]:
                        raise ValueError('Процес ще працює')
                if t['status'] not in RESUMABLE: raise ValueError('Перевірте стан завдання')
                if t['options']:
                    options=json.loads(t['options'])
                    options['ack_interrupted']=bool(ack)
                    policy=policy_for(state,wid,cfg)['role_limits'].get(step['role'],{})
                    schedule(db,tid,cfg|policy,options['wait_seconds'],manual=True)
                    db.execute("UPDATE tasks SET status='queued',result=NULL,control=NULL,options=?,updated=? WHERE id=?",
                               (json.dumps(options),now,tid))
                else: raise ValueError('Завдання не було запущене')
            db.execute("UPDATE steps SET state=?,attempts=attempts+1,finished=NULL WHERE id=?",('running' if tid else 'pending',step['id']))
            db.execute("UPDATE workflows SET state='running',updated=? WHERE id=?",(now,wid))
        elif action in ('pause','cancel') and w['state'] in ACTIVE|{'paused'}:
            target='paused' if action=='pause' else 'cancelled'
            if t and t['status'] in ('running','handoff'):
                db.execute('UPDATE tasks SET control=? WHERE id=?',('pause' if action=='pause' else 'stop',tid))
            else:
                if t:
                    if t['status'] not in ('queued','paused','retry_wait','paused_quota','pending'):
                        raise ValueError('Крок вже завершено')
                    db.execute('UPDATE tasks SET status=?,result=2,updated=? WHERE id=?',(target,now,tid))
                db.execute('UPDATE steps SET state=? WHERE id=?',(target,step['id']))
                db.execute('UPDATE workflows SET state=?,updated=? WHERE id=?',(target,now,wid))
        else: raise ValueError('Недопустимий перехід workflow')
        db.execute('INSERT INTO workflow_actions(workflow,step,action,reason,created) VALUES(?,?,?,?,?)',
                   (wid,step['id'],action,clean(ack)[:512],now))
    if action=='resume': start(state,pid)
