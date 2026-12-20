"""Disposable FTS5 workload. Initial indexing, warm refresh and query."""
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from orchestrator.knowledge import refresh,search
from orchestrator.console import current_project
from orchestrator.state import State


def measure(fn,n):
    runs=[]
    for _ in range(n):
        start=time.perf_counter()
        fn()
        runs.append(1000*(time.perf_counter()-start))
    return round(statistics.median(runs),3)


with tempfile.TemporaryDirectory() as folder:
    root=Path(folder)
    repo=root/'project'
    subprocess.run(['git','init','-q',repo],check=True)
    for i in range(200):
        (repo/f'm{i}.py').write_text(''.join(f'def symbol{i}_{j}():\n    return {j}\n' for j in range(50)))
    state=State(root)
    try:
        pid=current_project(state,repo)['id']
        print('initial ms',measure(lambda:refresh(state,pid,repo,{}),1))
        print('warm ms',measure(lambda:refresh(state,pid,repo,{}),3))
        print('query ms',measure(lambda:search(state,pid,repo,'symbol100_42',{},True),15))
        assert state.one('SELECT count(*) FROM fragments')[0]==10000
        assert search(state,pid,repo,'symbol100_42',{},True)
    finally:
        state.close()
