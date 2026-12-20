"""Offline combined Pilot and persistent runtime soak, isolated under TMPDIR."""
import argparse
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
from orchestrator.provenance import BUILD
from orchestrator.state import State,ensure_private
from scripts import persistent


async def client(root,seconds):
    from scripts.benchmark_tui import Center,load_config,sample
    deadline=time.monotonic()+45
    while not (root/'config.json').exists() or not (root/'large').exists():
        if time.monotonic()>deadline:
            raise TimeoutError('fixture')
        await asyncio.sleep(.2)
    with closing(State(root)) as state:
        app=Center(root,load_config(root))
        app.path=root/'project'
        async with app.run_test(size=(40,18)) as pilot:
            start=time.monotonic()
            count=0
            while time.monotonic()-start<seconds:
                tid=state.one('select max(id) from tasks')[0]
                await pilot.resize_terminal(*((40,18) if count%2 else (120,40)))
                app.open_action('stream',values={'task':str(tid),'after':'0'})
                await app.workers.wait_for_complete()
                app.action_back()
                await pilot.pause(.1)
                usage=sample(state)
                print(json.dumps(dict(t=time.monotonic()-start,build=BUILD,cycle=count,
                    cursor=app.cursor,workers=len(app.workers),screens=len(app.screen_stack),
                    cpu=time.process_time(),**usage)),file=sys.__stdout__,flush=True)
                if usage.get('VmRSS',0)>128*1024 or usage['fds']>512:
                    raise RuntimeError('TUI resource limit')
                count+=1
                await asyncio.sleep(2)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--seconds',type=int,required=True)
    p.add_argument('--report',type=Path,required=True)
    args=p.parse_args()
    if not 10<=args.seconds<=14400:
        p.error('10..14400 seconds')
    os.umask(0o077)
    args.rss_mib=192
    report=ensure_private(args.report)
    root=Path(tempfile.mkdtemp(prefix='pilot-soak-'))
    home=root/'home'
    home.mkdir()
    for k in list(os.environ):
        if k.startswith('MOCK_') or k.endswith('_API_KEY') or k in ('AI_AGENT_MCP_TOKEN','BRIDGE_TOKEN'):
            os.environ.pop(k,None)
    os.environ.update(HOME=str(home),AI_ORCHESTRATOR_HOME=str(root),GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM='1',CODEX_HOME=str(home/'.codex'),AGY_HOME=str(home/'.agy'),
        XDG_CACHE_HOME=str(home/'.cache'),XDG_CONFIG_HOME=str(home/'.config'))
    code='from scripts.persistent_tui import *; asyncio.run(client(Path(sys.argv[1]),int(sys.argv[2])))'
    with report.open('x') as out,Path(str(report)+'.tui').open('x') as ui,closing(State(root)) as state:
        with subprocess.Popen([sys.executable,'-B','-c',code,str(root),str(args.seconds)],cwd=BASE,
                              stdout=ui,stdin=subprocess.DEVNULL) as child:
            try:
                persistent.run(root,state,args,out)
                if child.wait(60) or os.fstat(ui.fileno()).st_size==0:
                    raise RuntimeError('TUI validation failed')
            finally:
                if child.poll() is None:
                    child.terminate()
    shutil.rmtree(root)


if __name__=='__main__':
    main()
