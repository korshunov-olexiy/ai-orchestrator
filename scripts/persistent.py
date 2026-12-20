"""Offline soak test. One real scheduler process, one private database, no provider CLI."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
from orchestrator import runtime,provenance
from orchestrator.console import current_project
from orchestrator.engine import load_config
from orchestrator.mcp_server import Tools
from orchestrator.state import State,identity
from orchestrator.tools import Ledger
from scripts.stress import metrics
from scripts.inspect_endurance import anchor_details
from orchestrator.scheduler import schedule

# Test-only sentinel, never a timed workload. Wall time can advance during
# Android suspend while monotonic time does not. Park far outside the test.
PARKED_UNTIL=253402300799.0


def clock_snapshot():
    """Separate wall adjustment from suspend where CLOCK_BOOTTIME exists."""
    boot=None
    if hasattr(time,'CLOCK_BOOTTIME'):
        try: boot=time.clock_gettime(time.CLOCK_BOOTTIME)
        except OSError: pass
    return time.monotonic(),time.time(),boot


def clock_fields(start, current):
    mono=current[0]-start[0]
    wall=current[1]-start[1]
    boot=None if start[2] is None or current[2] is None else current[2]-start[2]
    return dict(elapsed=round(mono,3),wall_time=current[1],wall_elapsed=round(wall,3),
                wall_minus_monotonic=round(wall-mono,3),
                boottime_elapsed=None if boot is None else round(boot,3),
                suspend_estimate=None if boot is None else round(max(0,boot-mono),3),
                wall_minus_boottime=None if boot is None else round(wall-boot,3))


def check_anchor(state, anchor):
    row=state.one("SELECT t.status,t.result,t.reason,s.next_retry_at,s.deadline FROM tasks t LEFT JOIN schedule s ON s.task=t.id WHERE t.id=?",(anchor,))
    if (not row or row[0]!='queued' or row[1] is not None or row[3]!=PARKED_UNTIL
            or row[4]!=PARKED_UNTIL or state.one("SELECT 1 FROM runs WHERE task_id=?",(anchor,))):
        raise RuntimeError(f"anchor invariant violated: {dict(row) if row else 'missing'}")
    return dict(row)


def park_anchor(state, anchor):
    state.write("UPDATE schedule SET next_retry_at=?,deadline=? WHERE task=?",(PARKED_UNTIL,PARKED_UNTIL,anchor))
    check_anchor(state,anchor)


def stop_anchor(state, anchor):
    check_anchor(state,anchor)
    runtime.control(state,anchor,'stop')
    row=state.task(anchor)
    if row['status']!='cancelled' or row['result']!=2 or state.one("SELECT 1 FROM runs WHERE task_id=?",(anchor,)):
        raise RuntimeError("anchor cancellation failed")


def file_sizes(folder):
    sizes={}
    for path in folder.glob('runtime.db*'):
        try: sizes[path.name]=path.stat().st_size
        except FileNotFoundError: pass
    return sizes



def log_bytes(data):
    total=0
    for folder in ('jobs','logs'):
        for path in (data/folder).rglob('*'):
            try:
                if path.is_file() and not path.is_symlink(): total+=path.stat().st_size
            except FileNotFoundError:
                pass  # Runtime may rotate a completed run between list and stat.
    return total


def run(root,state,args,out):
    repo=root/'project'
    subprocess.run(['git','init','-q',repo],check=True)
    project=current_project(state,repo)['id']
    cfg=load_config(root)
    cfg.update(agy_auto_models=False,quota_cooldown_seconds=3,log_keep=8,timeout_seconds=30,
               history={'codex_home':str(root/'none'),'agy_home':str(root/'none')})
    cfg['bridge']['auto_start']=False
    for name,spec in cfg['agents'].items():
        spec.update(command=[sys.executable,str(BASE/'tests/mock_agent.py'),name],env={'MOCK_PERSISTENT':'1'})
    (root/'config.json').write_text(json.dumps(cfg))

    def enqueue(label,order,dependency=None):
        tid=state.create(project,label)
        # A cancellation fixture is blocked from the moment it is queued.
        def scheduled(db,tid,cfg,wait,priority=0,**kw):
            return schedule(db,tid,cfg,wait,priority,dependency=dependency,**kw)
        with patch.object(runtime,'start'),patch.object(runtime,'say'),patch.object(runtime,'schedule',scheduled):
            runtime.submit(state,tid,cfg,order,True,True,180,detach=True)
        return tid

    # A distant scheduled item keeps this on-demand runtime alive between arrivals.
    anchor=enqueue('idle deadline',['agy'])
    park_anchor(state,anchor)
    runtime.start(state,project,memory_profile=getattr(args,'profile_memory',False))
    pid,stamp=state.one('SELECT pid,identity FROM runtime_state')
    clocks=clock_snapshot()
    started=clocks[0]
    tools=Tools(repo,ledger=Ledger(root,project,anchor,None))
    sent=cancelled=errors=0
    expected={}
    def write(**values):
        print(json.dumps(dict(**clock_fields(clocks,clock_snapshot()),pid=pid,identity=stamp,
                              build=provenance.BUILD,schema=2,**values)),file=out,flush=True)
    try:
        write(event='start',requested=args.seconds,anchor=anchor,rss_limit=args.rss_mib*1048576,
              anchor_state=anchor_details(state.db,anchor),profile_memory=bool(getattr(args,'profile_memory',False)))
        with contextlib.closing(sqlite3.connect(state.data/'runtime.db',timeout=5)) as other:
            while time.monotonic()-started<args.seconds:
                if identity(pid)!=stamp or not runtime.alive(state,project): raise RuntimeError('runtime changed')
                check_anchor(state,anchor)
                if shutil.disk_usage(root).free<268435456: raise RuntimeError('disk limit')
                pending=state.one('SELECT count(*) FROM tasks WHERE result IS NULL AND id<>?',(anchor,))[0]
                if pending<7:
                    for _ in range(3):
                        n=sent%16
                        label='failover' if n==0 else 'defer' if n==1 else 'error' if n==2 else 'regular'
                        tid=enqueue(f'persistent-{label}-{sent}',['codex','agy'] if n==0 else ['codex'] if n==1 else ['agy'],dependency=anchor if n==3 else None)
                        expected[tid]='failed' if n==2 else 'cancelled' if n==3 else 'done'
                        sent+=1
                        if n==2: errors+=1
                        if n==3:
                            runtime.control(state,tid,'stop')
                            cancelled+=1
                        state.event(tid,None,'detach','offline')
                        with contextlib.redirect_stdout(io.StringIO()):
                            runtime.follow(state,tid,watch=False,interactive=True)
                with other:
                    other.execute('BEGIN IMMEDIATE')
                    time.sleep(.025)
                if tools.call('project_info',{})['isError']: raise RuntimeError('MCP')
                if not (root/'large').exists():
                    job=tools.run([sys.executable,'-c','print("z"*1048576+"END")'],repo,15)
                    if job['exit_code'] or 'END' not in tools.ledger.output(job['id'],'stdout',1048576)['text']:
                        raise RuntimeError('journal')
                    if log_bytes(state.data)<1048576: raise RuntimeError('journal metrics')
                    (root/'large').touch()
                measured=metrics(pid)
                if measured is None: raise RuntimeError('runtime metrics unavailable')
                rss,fds=measured
                if rss>args.rss_mib*1048576 or fds>512: raise RuntimeError('resource limit')
                fields=Path('/proc',str(pid),'stat').read_text().rsplit(')',1)[1].split()
                before=time.perf_counter()
                done=state.one("SELECT count(*) FROM tasks WHERE status='done'")[0]
                latency=(time.perf_counter()-before)*1000
                active=state.all("SELECT pid FROM runs WHERE status='running' AND pid IS NOT NULL")
                children=[m[0] for row in active if (m:=metrics(row[0]))]
                anchor_state=check_anchor(state,anchor)
                write(event='sample',rss=rss,fds=fds,processes=1+len(active),child_rss=sum(children) if children else None,
                      anchor_status=anchor_state['status'],anchor_next_retry_at=anchor_state['next_retry_at'],
                      cpu_s=sum(map(int,fields[11:15]))/os.sysconf('SC_CLK_TCK'),done=done,sent=sent,
                      files=file_sizes(state.data),
                      logs=log_bytes(state.data),
                      status_ms=latency,uncertain=state.one("SELECT count(*) FROM jobs WHERE state='uncertain'")[0],
                      failovers=state.one("SELECT count(*) FROM failover_transitions WHERE status='destination_completed'")[0])
                time.sleep(min(2,max(0,args.seconds-(time.monotonic()-started))))
        load_seconds=time.monotonic()-started
        # Drain while the anchor still fences the same runtime. Drain time
        # does not count towards the requested observation duration.
        drain_until=time.monotonic()+120
        while state.one('SELECT 1 FROM tasks WHERE id<>? AND result IS NULL',(anchor,)):
            check_anchor(state,anchor)
            if not runtime.alive(state,project) or identity(pid)!=stamp: raise RuntimeError('runtime changed during drain')
            if time.monotonic()>=drain_until: raise RuntimeError('workload drain timeout')
            time.sleep(.25)
        if identity(pid)!=stamp or not runtime.alive(state,project): raise RuntimeError('runtime changed before anchor cancellation')
        # Optional quiet phase separates active growth from idle cache behavior.
        if getattr(args,'profile_memory',False):
            idle_until=time.monotonic()+args.profile_idle_seconds
            while time.monotonic()<idle_until:
                check_anchor(state,anchor)
                if identity(pid)!=stamp or not runtime.alive(state,project): raise RuntimeError('runtime changed during profile idle')
                measured=metrics(pid)
                if measured is None or measured[0]>args.rss_mib*1048576 or measured[1]>512:
                    raise RuntimeError('resource limit during profile idle')
                time.sleep(min(1,max(0,idle_until-time.monotonic())))
        stop_anchor(state,anchor)
        until=time.monotonic()+30
        while runtime.alive(state,project) and time.monotonic()<until:
            time.sleep(.25)
        summary=dict(state.all('SELECT status,count(*) FROM tasks WHERE id<>? GROUP BY status',(anchor,)))
        actual={r[0]:(r[1],r[2]) for r in state.all('SELECT id,status,result FROM tasks WHERE id<>?',(anchor,))}
        unexpected=sum(1 for tid,status in expected.items() if tid not in actual or actual[tid][0]!=status
                       or (actual[tid][1]!=0 if status=='done' else actual[tid][1] in (None,0)))
        unexpected+=len(actual.keys()-expected.keys())
        switches=state.one("SELECT count(*) FROM failover_transitions WHERE status='destination_completed' AND mode='synthetic_test'")[0]
        waits=state.one("SELECT count(*) FROM schedule WHERE retries>0")[0]
        uncertain=state.one("SELECT count(*) FROM jobs WHERE state='uncertain'")[0]
        write(event='summary',summary=summary,unexpected=unexpected,uncertain=uncertain,switches=switches,deferrals=waits,
              load_seconds=load_seconds,sent=sent,cancelled=cancelled,errors=errors,anchor_cancelled=True,
              anchor_state=anchor_details(state.db,anchor))
        if (load_seconds<args.seconds or unexpected or summary.get('failed',0)!=errors or summary.get('cancelled',0)!=cancelled
                or not switches or not waits or uncertain or state.one('SELECT 1 FROM runtime_state')
                or state.one('PRAGMA integrity_check')[0]!='ok' or state.all('PRAGMA foreign_key_check')):
            raise RuntimeError('unexpected results')
        if getattr(args,'profile_memory',False):
            until=time.monotonic()+30
            while not (root/'memory-profile.jsonl').is_file() and time.monotonic()<until:
                time.sleep(.1)
            if not (root/'memory-profile.jsonl').is_file(): raise RuntimeError('missing final memory profile')
        write(event='passed',requested=args.seconds)
    except BaseException as exc:
        try: details=anchor_details(state.db,anchor)
        except sqlite3.Error as diag: details={'diagnostic_error':str(diag)[:200]}
        write(event='stopped',reason=str(exc)[:500],retained=str(root),anchor_state=details,
              sent=sent,expected_errors=errors,expected_cancelled=cancelled)
        state.write('UPDATE runtime_state SET stop=1 WHERE project_id=? AND pid=? AND identity=?',(project,pid,stamp))
        # Preserve diagnostics; do not signal a potentially reused PID.
        until=time.monotonic()+15
        while runtime.alive(state,project) and time.monotonic()<until: time.sleep(.25)
        raise
    finally: tools.close()


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--seconds',type=int,required=True)
    p.add_argument('--rss-mib',type=int,default=192)
    p.add_argument('--report',type=Path,required=True)
    p.add_argument('--profile-memory',action='store_true',help='Separate tracemalloc report; profiling overhead affects measurements')
    p.add_argument('--profile-idle-seconds',type=int,default=45,help='Quiet phase after workload drain (profile mode only)')
    args=p.parse_args()
    if not 0<=args.profile_idle_seconds<=300: p.error('profile-idle-seconds 0..300')
    if not 10<=args.seconds<=14400 or not 32<=args.rss_mib<=512: p.error('seconds 10..14400, rss-mib 32..512')
    profile_dest=args.report.with_name(args.report.name+'.profile.jsonl')
    if args.profile_memory and (profile_dest.exists() or profile_dest.is_symlink()): p.error('Profile report already exists')
    os.umask(0o077)
    for k in list(os.environ):
        if k.startswith('MOCK_'): os.environ.pop(k)
    with args.report.open('x') as out:
        root=Path(tempfile.mkdtemp(prefix='ai-agent-endurance-'))
        home=root/'fixture-home'; home.mkdir(mode=0o700)
        with patch.dict(os.environ,{'HOME':str(home),'XDG_CONFIG_HOME':str(home/'.config'),
                                   'XDG_CACHE_HOME':str(home/'.cache'),'GIT_CONFIG_GLOBAL':os.devnull,
                                   'GIT_CONFIG_NOSYSTEM':'1','CODEX_HOME':str(home/'.codex'),
                                   'AGY_HOME':str(home/'.agy')}):
            try:
                with contextlib.closing(State(root)) as state: run(root,state,args,out)
            finally:
                if args.profile_memory:
                    src=root/'memory-profile.jsonl'
                    if not src.is_file(): src=root/'memory-profile.partial'
                    if src.is_file():
                        with src.open('rb') as source, profile_dest.open('xb') as dest:
                            shutil.copyfileobj(source,dest)
        shutil.rmtree(root)
