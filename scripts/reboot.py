"""Manual device reboot probe. Only touches this script's private fixture."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from orchestrator import runtime,workflow,mcp,__version__,provenance
from orchestrator.console import current_project
from orchestrator.state import State,identity

ROOT=Path.home()/'.local/share/ai-orchestrator-reboot-rc6'
RECEIPTS=Path.home()/'.local/share/ai-orchestrator-readiness'/__version__/'reboots'
MARKER=ROOT/'probe.json'


def boot():
    value=Path('/proc/sys/kernel/random/boot_id').read_bytes().strip()
    if not value: raise RuntimeError('Немає boot_id')
    return hashlib.sha256(value).hexdigest()


def wait(predicate):
    for _ in range(200):
        if predicate(): return
        time.sleep(.1)
    raise RuntimeError('Час очікування вичерпано')


def prepare():
    if ROOT.exists() or ROOT.is_symlink(): raise RuntimeError('Попередню пробу збережено. Спершу verify.')
    current=boot()
    if mcp.port_busy(): raise RuntimeError('Спочатку завершіть активний MCP')
    ROOT.mkdir(parents=True,mode=0o700)
    repo=ROOT/'repo'
    subprocess.run(['git','init','-q',repo],check=True)
    profile=ROOT/'profile.json'
    profile.write_text(json.dumps({'checks':{'sleep':[sys.executable,'-c','import time; time.sleep(900)']}}))
    with contextlib.closing(State(ROOT)) as state:
        pid=current_project(state,repo)['id']
        workflow.profile(state,pid,profile)
        wid=workflow.create(state,pid,'verify')
        runtime.start(state,pid)
        wait(lambda: state.one("SELECT 1 FROM jobs WHERE state='running' AND identity IS NOT NULL"))
        job=state.one('SELECT id,pid,identity FROM jobs')
        task=state.one('SELECT task_id FROM jobs')[0]
        if not job[2] or not state.one("SELECT id FROM checkpoints WHERE phase='before'"):
            raise RuntimeError('Немає ідентичності або checkpoint')
        MARKER.write_text(json.dumps(dict(boot=current,project=pid,workflow=wid,job=list(job),task=task,version=__version__,build=provenance.BUILD,home=str(ROOT))))
    print('Збережіть іншу роботу. Протягом 15 хв вручну перезавантажте телефон і виконайте verify.')


def verify(data):
    if boot()==data['boot']: raise RuntimeError('pending — boot_id не змінився')
    if (data.get('build')!=provenance.BUILD or data.get('version')!=__version__ or data.get('home')!=str(ROOT)):
        raise RuntimeError('Інша збірка або каталог проби')
    key,pid,previous=data['job']
    if not previous or identity(pid)==previous: raise RuntimeError('PID проби ще активний або немає identity')
    if mcp.port_busy(): raise RuntimeError('Порт MCP зайнятий')
    with contextlib.closing(State(ROOT)) as state:
        project=data['project']
        if runtime.alive(state,project): raise RuntimeError('Активна lease')
        if state.one('PRAGMA integrity_check')[0]!='ok' or state.all('PRAGMA foreign_key_check'):
            raise RuntimeError('Порушена цілісність SQLite')
        # Never start a worker on an unexpected queue in the probe directory.
        if state.one('SELECT count(*) FROM tasks')[0]!=1 or state.one('SELECT count(*) FROM steps')[0]!=1:
            raise RuntimeError('Очікується одне завдання й один крок')
        step=state.one("""SELECT s.task,t.status FROM workflows w JOIN steps s ON s.workflow=w.id
            JOIN tasks t ON t.id=s.task WHERE w.id=? AND w.project_id=? AND t.project_id=?
            AND w.mode='verify' AND s.role='verify' AND s.attempts=1""",(data['workflow'],project,project))
        if not step or step[0]!=data['task'] or step[1] not in ('running','interrupted','uncertain'):
            raise RuntimeError('Не підтверджено перерваний крок verify')
        if not state.one("SELECT 1 FROM checkpoints WHERE task_id=? AND phase='before'",(step[0],)):
            raise RuntimeError('Немає початкової контрольної точки')
        if state.one('SELECT 1 FROM workflow_actions'):
            raise RuntimeError('Виявлено ручне керування workflow')
        runtime.start(state,project)
        wait(lambda: not runtime.alive(state,project))
        w=state.one('SELECT state FROM workflows WHERE id=?',(data['workflow'],))
        if not w or w[0] not in ('interrupted','uncertain'):
            raise RuntimeError(f'Неочікуваний стан workflow {w[0] if w else None}')
        jobs=state.all('SELECT id,pid,identity,project_id,task_id,state,exit_code,started,finished FROM jobs')
        if len(jobs)!=1 or tuple(jobs[0][:5])!=(key,pid,previous,project,step[0]):
            raise RuntimeError(f'Не збігається ідентичність або кількість job ({len(jobs)})')
        status,code,started,finished=jobs[0][5:]
        lost=status=='uncertain' and code is None and finished is None
        stopped=(status=='cancelled' and code in (-signal.SIGTERM,-signal.SIGKILL)
                 and started is not None and finished is not None and finished>=started)
        if not (lost or stopped):
            raise RuntimeError(f'Не підтверджено завершення job ({status}, exit_code={code}, finished={finished})')
        if state.one('SELECT 1 FROM runtime_state'): raise RuntimeError('Залишилася lease runtime')
        if mcp.port_busy(): raise RuntimeError('Порт MCP зайнятий після відновлення')
    print(f'boot_id змінився, workflow={w[0]}, один job={status}, exit_code={code}, SQLite OK, блокування звільнено.')


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['prepare','verify','cleanup'])
    action=parser.parse_args().action
    if action=='prepare': return prepare()
    if ROOT.is_symlink() or MARKER.is_symlink(): raise ValueError('symlink')
    data=json.loads(MARKER.read_text())
    receipt=RECEIPTS/(hashlib.sha256(MARKER.read_bytes()).hexdigest()+'.json')
    if action=='verify':
        verify(data)
        RECEIPTS.mkdir(mode=0o700,parents=True,exist_ok=True)
        if not receipt.exists(): mcp.atomic_json(receipt,dict(probe=data,verified_boot=boot(),status='verified',time=time.time()))
        print('Приватний доказ',receipt)
        return
    if not receipt.exists() or json.loads(receipt.read_text()).get('probe')!=data:
        raise RuntimeError('Спочатку успішна verify')
    with contextlib.closing(State(ROOT)) as state:
        if runtime.alive(state,data['project']) or identity(data['job'][1])==data['job'][2]:
            raise RuntimeError('Проба ще працює')
    shutil.rmtree(ROOT)


if __name__=='__main__':
    try: main()
    except RuntimeError as exc: raise SystemExit(str(exc)) from None
