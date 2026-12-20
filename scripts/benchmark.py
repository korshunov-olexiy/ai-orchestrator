"""Offline microbenchmarks on a disposable repository. Run with python3 -B."""
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from orchestrator.gitstate import snapshot
from orchestrator.console import current_project, create_task, search_memory
from orchestrator.state import State
from orchestrator.engine import context_prompt, load_config
from orchestrator.events import Stream, normalize


def bench(name,n,func):
    start=time.perf_counter()
    for _ in range(n):
        func()
    print(name,round(1000*(time.perf_counter()-start)/n,3),'ms')


def stream():
    output=Stream('codex')
    line=json.dumps({'type':'agent_message.delta','delta':'abcdefghij\n'})
    for _ in range(10000):
        output.feed(normalize('codex',json.loads(line)))


with tempfile.TemporaryDirectory() as d:
    root=Path(d)
    repo=root/'repo'
    subprocess.run(['git','init','-q',str(repo)],check=True)
    path=repo/'file'
    path.write_text('aaa\n')
    subprocess.run(['git','-C',str(repo),'add','file'],check=True)
    path.write_text('ccc\n')
    snap=snapshot(repo)
    state=State(root)
    project=current_project(state,repo)
    tid=create_task(state,project,'Use password=fixture123 in the test',load_config(root))
    sql="""INSERT INTO memory_items(project_id,created,body,kind,source,trust)
           VALUES(1,?,?,'artifact','benchmark','claim')"""
    if state.one('PRAGMA user_version')[0]==3:
        sql='INSERT INTO notes(project_id,created,text) VALUES(1,?,?)'
    with state.db:
        state.db.executemany(sql,((i+1,'item '+str(i)) for i in range(10000)))
    bench('search10k',10,lambda:search_memory(state,project,'9999'))
    bench('ctx',10,lambda:context_prompt(state,state.task(tid),snap,'codex',18000))
    bench('snap',6,lambda:snapshot(repo))
    bench('status',500,lambda:state.task(tid))
    bench('stream',2,stream)
    state.close()
