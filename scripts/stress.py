"""Offline Termux workload. No provider calls or changes to live projects."""
import argparse,random,sqlite3,shutil
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
from orchestrator import runtime
from orchestrator.console import current_project
from orchestrator.engine import load_config
from orchestrator.mcp_server import Tools,dispatch
from orchestrator.state import State
from orchestrator.tools import Ledger


def metrics(pid):
    proc=Path('/proc')/str(pid)
    try:
        rss=int((proc/'statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')
        return (rss,len(list((proc/'fd').iterdir())))
    except OSError: return None


def exercise(folder,n,args):
    root=Path(folder)
    state=State(root)
    cfg=load_config(root)
    cfg['bridge']['auto_start']=False
    for agent,spec in cfg['agents'].items():
        spec['command']=[sys.executable,str(BASE/'tests/mock_agent.py'),agent]
    (root/'config.json').write_text(json.dumps(cfg))
    latency=[]
    samples=[]
    children=[]
    counts=[]
    rand=random.Random(args.seed)
    cancelled=0
    start=time.monotonic()
    threads=[]
    try:
        for i in range(args.projects):
            repo=root/f'repo{i}'
            subprocess.run(['git','init','-q',repo],check=True)
            pid=current_project(state,repo)['id']
            prior=None
            stops=set(rand.sample(range(n),n//10))
            with patch.object(runtime,'start'),patch.object(runtime,'say'):
                for j in range(n):
                    prior=state.create(pid,f'offline {j}',prior)
                    runtime.submit(state,prior,cfg,['codex' if not i else 'agy'],True,False,0,detach=True)
                    if j in stops:
                        runtime.control(state,prior,'stop')
                        cancelled+=1
            threads.append(pid)
        launch=time.monotonic()
        waiting=threads[args.workers:]
        active=threads[:args.workers]
        for project in active: runtime.start(state,project)
        if args.faults:
            other=sqlite3.connect(state.data/'runtime.db')
            with other:
                other.execute('BEGIN IMMEDIATE')
                time.sleep(.1)
            other.close()
        startup=time.monotonic()-launch
        tools=Tools(repo,ledger=Ledger(root,pid,prior,None))
        try:
            for j in range(2000):
                if j%2:
                    assert 'error' in dispatch(tools,{'jsonrpc':'2.0','method':42,'id':j})
                else:
                    assert not tools.call('project_info',{})['isError']
                state.event(prior,None,'detach',str(j))
            if args.faults:
                assert tools.run([sys.executable,'-c','raise SystemExit(3)'],repo,10)['exit_code']==3
            output=tools.run([sys.executable,'-c',f'print("A"*{args.log_bytes}+"END")'],repo,90)
            assert output['exit_code']==0
            assert tools.ledger.output(output['id'],'stdout',args.log_bytes)['text'].strip()=='END'
        finally:
            tools.close()
        while active or waiting:
            active=[p for p in active if runtime.alive(state,p)]
            while waiting and len(active)<args.workers:
                project=waiting.pop(0)
                runtime.start(state,project)
                active.append(project)
            rows=state.all("SELECT pid FROM runs WHERE status='running' UNION SELECT pid FROM jobs WHERE state='running'")
            counts.append(len(active)+len(rows))
            for row in rows:
                if row[0] and (pair:=metrics(row[0])): children.append(pair)
            before=time.perf_counter()
            state.task(prior)
            latency.append((time.perf_counter()-before)*1000)
            for r in state.all('SELECT pid FROM runtime_state'):
                pair=metrics(r[0])
                if pair: samples.append(pair)
            if time.monotonic()-start>max(120,n*10*args.projects): raise TimeoutError('runtime')
            time.sleep(.25)
        summary=dict(state.all('SELECT status,count(*) FROM tasks GROUP BY status'))
        if args.faults:
            for project in threads:
                runtime.start(state,project)
                for _ in range(100):
                    if not runtime.alive(state,project): break
                    time.sleep(.05)
                assert not runtime.alive(state,project)
        if summary.get('done')!=args.projects*n-cancelled or summary.get('cancelled',0)!=cancelled:
            failures=state.all("SELECT detail FROM events WHERE kind='output' AND detail LIKE 'Зупинка%' LIMIT 5")
            raise AssertionError((summary,[r[0] for r in failures]))
        assert state.one('PRAGMA integrity_check')[0]=='ok' and not state.all('PRAGMA foreign_key_check')
        queued=[row[0] for row in state.all('SELECT (min(r.started)-t.created)*1000 FROM runs r JOIN tasks t ON r.task_id=t.id GROUP BY t.id')]
        return dict(failovers=state.one("SELECT count(*) FROM failover_transitions WHERE destination_started_at IS NOT NULL")[0],
                   median_queue_ms=round(statistics.median(queued),2) if queued else None,tasks=summary,planned_cancel=cancelled,unexpected=0,
                   uncertain_jobs=state.one("SELECT count(*) FROM jobs WHERE state='uncertain'")[0],
                   peak_observed_processes=max(counts,default=0),
                   child_peak_RSS=max((r[0] for r in children),default=None),events=state.one('SELECT count(*) FROM events')[0],
                   wall_s=round(time.monotonic()-start,2),startup_s=round(startup,3),
                   parent_changes=state.db.total_changes,files={p.name:p.stat().st_size for p in state.data.glob('runtime.db*')},
                   logs=sum(p.stat().st_size for p in state.data.rglob('*') if p.is_file() and not p.name.startswith('runtime.db')),
                   median_status_ms=round(statistics.median(latency),4) if latency else None,
                   worker_peak_RSS=max((r[0] for r in samples),default=None),
                   worker_fd_range=(min((r[1] for r in samples),default=None),max((r[1] for r in samples),default=None)))
    except BaseException as exc:
        (root/'failure.json').write_text(json.dumps(dict(reason=type(exc).__name__,events=[list(r) for r in state.all('SELECT id,kind FROM events ORDER BY id DESC LIMIT 20')])))
        raise
    finally:
        state.close()


if __name__=='__main__':
    cli=argparse.ArgumentParser()
    cli.add_argument('--tasks',type=int,default=100,help='На проєкт')
    cli.add_argument('--seconds',type=int,default=0,help='Мінімальна тривалість')
    cli.add_argument('--projects',type=int,default=2)
    cli.add_argument('--workers',type=int,default=2)
    cli.add_argument('--seed',type=int,default=42)
    cli.add_argument('--profile',choices=['quick','standard','endurance'])
    cli.add_argument('--report',type=Path)
    cli.add_argument('--faults',action='store_true')
    cli.add_argument('--log-bytes',type=int,default=12000000)
    args=cli.parse_args()
    if not (1<=args.tasks and 0<=args.seconds and 1<=args.workers<=8 and
            1<=args.projects<=32 and 1<=args.log_bytes<=16000000): cli.error('Некоректні межі')
    os.umask(0o077)
    for key in list(os.environ):
        if key.startswith('MOCK_'): os.environ.pop(key)
    os.environ['MOCK_STRESS']='1'
    stop=time.monotonic()+(args.seconds or {'quick':150,'standard':900,'endurance':3600}.get(args.profile,0))
    report=dict(seed=args.seed,projects=args.projects,workers=args.workers,batches=[])
    out=args.report.open('x') if args.report else None
    report["before"]=metrics(os.getpid())
    try:
        while True:
            if shutil.disk_usage(tempfile.gettempdir()).free<268435456: raise RuntimeError('Мало місця')
            folder=tempfile.mkdtemp()
            try:
                batch=exercise(folder,args.tasks,args)
            except BaseException as exc:
                report.update(failure=type(exc).__name__,retained=folder)
                raise
            report['batches'].append(batch)
            print(json.dumps(batch),flush=True)
            shutil.rmtree(folder)
            if time.monotonic()>=stop: break
    finally:
        children=resource.getrusage(resource.RUSAGE_CHILDREN)
        report.update(after=metrics(os.getpid()),child_cpu_s=children.ru_utime+children.ru_stime)
        if out:
            json.dump(report,out)
            out.close()
