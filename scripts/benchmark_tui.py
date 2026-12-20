"""Private, offline Pilot navigation benchmark on synthetic SQLite history."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from scripts.benchmark_performance import seed
from orchestrator.engine import load_config
from orchestrator.provenance import BUILD
from orchestrator.state import State
from orchestrator.tui.app import Center


def sample(db):
    result={'fds':len(list(Path('/proc/self/fd').iterdir()))}
    for name in ('status','smaps_rollup'):
        try:
            fields={line.split(':')[0]:int(line.split()[1])
                    for line in Path('/proc/self',name).read_text().splitlines()
                    if line.startswith(('VmRSS:','VmHWM:','Pss:','Private_Clean:','Private_Dirty:'))}
            result.update(fields)
            if 'Private_Clean' in fields and 'Private_Dirty' in fields:
                result['uss']=fields['Private_Clean']+fields['Private_Dirty']
        except OSError:
            pass
    for path in db.data.glob('runtime.db*'):
        result[path.name]=path.stat().st_size
    if tracemalloc.is_tracing():
        result['python_bytes'],result['python_peak']=tracemalloc.get_traced_memory()
        result['tracer_bytes']=tracemalloc.get_tracemalloc_memory()
    return result


async def measure(root,args):
    repo=root/'project'
    subprocess.run(['git','init','-q',str(repo)],check=True)
    db=State(root)
    try:
        seed(db.db,6300)
        db.write('UPDATE projects SET path=? WHERE id=1',(str(repo),))
        with db.db:
            db.db.executemany("insert into events(task_id,created,kind,detail) values(1,1,'output',?)",
                              [('x'*4096,)]*1000)
        if args.trace:
            tracemalloc.start()
        report={'build':BUILD,'cycles':args.cycles,'trace':args.trace,'start':sample(db)}
        started=time.perf_counter()
        app=Center(root,load_config(root))
        app.path=repo
        async with app.run_test(size=(80,24)) as pilot:
            await app.workers.wait_for_complete()
            report['startup_ms']=round((time.perf_counter()-started)*1000,2)
            latencies=[]
            samples={}
            for n in range(args.cycles):
                if n%10==0:
                    await pilot.resize_terminal(*((40,18) if n%20 else (120,40)))
                key=('tasks','stream','queue','status')[n%4]
                start=time.perf_counter()
                app.open_action(key,values={'task':'1','after':'0'} if key=='stream' else None)
                await app.workers.wait_for_complete()
                await pilot.pause(0.01)
                if key=='stream' and app.cursor<8:
                    raise AssertionError('Не прочитано сторінку журналу')
                latencies.append((time.perf_counter()-start)*1000)
                samples.setdefault(key,[]).append(latencies[-1])
                if app.follow:
                    app.action_back()
            report['median_ms']=round(statistics.median(latencies),2)
            report['p95_ms']=round(sorted(latencies)[int(.95*(len(latencies)-1))],2)
            report['by_action_ms']={k:dict(n=len(v),median=round(statistics.median(v),2),
                p95=round(sorted(v)[int(.95*(len(v)-1))],2)) for k,v in samples.items()}
            report['warm']=sample(db)
            report['workers']=len(app.workers)
            report['screens']=len(app.screen_stack)
            report['cursors']=len(app.cursors)
            start=time.process_time()
            await asyncio.sleep(args.idle)
            report['idle_s']=args.idle
            report['idle_cpu_percent']=round((time.process_time()-start)*100/args.idle,3)
            report['end']=sample(db)
        return report
    finally:
        db.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--cycles',type=int,default=100)
    parser.add_argument('--idle',type=float,default=45)
    parser.add_argument('--trace',action='store_true')
    args=parser.parse_args()
    if args.cycles<1 or args.idle<=0:
        parser.error('positive cycles and idle required')
    with tempfile.TemporaryDirectory() as tmp:
        os.environ['HOME']=tmp
        print(json.dumps(asyncio.run(measure(Path(tmp),args))))
