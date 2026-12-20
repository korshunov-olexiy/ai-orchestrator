"""Disposable SQLite benchmark; same data and SQL before/after additive indexes.

No provider CLI, production database, network, or timing-based pass criterion.
"""
import argparse
import contextlib
import json
from pathlib import Path
import sqlite3
import statistics
import sys
import tempfile
import time

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
from orchestrator.performance import INDEXES, ensure_indexes
from orchestrator.state import State

QUERIES={
    'status_done': ("SELECT count(*) FROM tasks WHERE status='done'",()),
    'unfinished': ('SELECT count(*) FROM tasks WHERE result IS NULL AND id<>?',(1,)),
    'prior_active': ("""SELECT 1 FROM tasks x WHERE x.conversation_id=? AND x.id<?
                  AND x.status IN ('queued','paused_quota','retry_wait','running') AND x.result IS NULL""",None),
    'last_checkpoint': ('SELECT phase,created,snapshot FROM checkpoints WHERE task_id=? ORDER BY id DESC LIMIT 1',None),
    'history_sources': ("SELECT DISTINCT source FROM memory_items WHERE project_id=? AND active=1 AND trust='history' AND source LIKE '%/%'",(1,)),
    'rotate_logs': ("""SELECT r.id,r.log_dir FROM runs r JOIN tasks t ON t.id=r.task_id
        WHERE t.status IN ('done','cancelled') AND r.finished IS NOT NULL AND r.log_dir<>''
        AND NOT EXISTS(SELECT 1 FROM evidence e WHERE e.run_id=r.id AND e.resolution IN ('unresolved','unknown_outcome'))
        ORDER BY r.id DESC LIMIT 8 OFFSET ?""",(8,)),
}


def seed(db,n):
    with db:
        db.execute("INSERT INTO projects VALUES(1,'benchmark','/offline-benchmark')")
        db.executemany('INSERT INTO conversations(id,project_id,created) VALUES(?,1,1)',((i,) for i in range(1,n+1)))
        db.executemany("INSERT INTO messages(id,conversation_id,role,body,created) VALUES(?,?,'user','fixture',1)",((i,i) for i in range(1,n+1)))
        db.executemany('''INSERT INTO tasks(id,project_id,conversation_id,message_id,request_id,status,created,updated,result)
            VALUES(?,1,?,?,?,?,1,1,?)''',((i,i,i,str(i),'queued' if i>n-7 else 'failed' if i%16==2 else 'done',None if i>n-7 else 1 if i%16==2 else 0) for i in range(1,n+1)))
        db.executemany("INSERT INTO checkpoints(task_id,phase,created,snapshot) VALUES(?,'after',1,'{}')",((i,) for i in range(1,n+1)))
        db.executemany("INSERT INTO memory_items(project_id,conversation_id,kind,message_id,source,created,trust) VALUES(1,?,'requirement',?,'user',1,'user')",((i,i) for i in range(1,n+1)))
        db.executemany("INSERT INTO runs(task_id,agent,status,started,finished,log_dir) VALUES(?,'agy','success',1,2,?)",((i,'fixture' if i%257==0 or i>n-20 else '') for i in range(1,n-6)))


def measure(db,sql,args,repeats):
    plan=[r[3] for r in db.execute('EXPLAIN QUERY PLAN '+sql,args)]
    result=[tuple(r) for r in db.execute(sql,args)]
    for _ in range(5): db.execute(sql,args).fetchall()
    timings=[]
    for _ in range(repeats):
        start=time.perf_counter_ns(); db.execute(sql,args).fetchall(); timings.append((time.perf_counter_ns()-start)/1e6)
    return dict(plan=plan,median_ms=round(statistics.median(timings),6),p95_ms=round(sorted(timings)[int((len(timings)-1)*.95)],6)),result


def benchmark(n,repeats):
    with tempfile.TemporaryDirectory(prefix='ai-agent-sql-bench-') as folder, contextlib.closing(State(Path(folder))) as state:
        db=state.db
        with db:
            for name in INDEXES: db.execute('DROP INDEX '+name)
        seed(db,n)
        params={**QUERIES,'prior_active':(QUERIES['prior_active'][0],(n,n)),
                'last_checkpoint':(QUERIES['last_checkpoint'][0],(n//2,))}
        base={key:measure(db,*query,repeats) for key,query in params.items()}
        ensure_indexes(db)
        result={}
        for key,query in params.items():
            after,rows=measure(db,*query,repeats)
            before,expected=base[key]
            if rows!=expected: raise RuntimeError('Query results changed: '+key)
            result[key]=dict(before=before,after=after,equal=True)
        if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchone():
            raise RuntimeError('SQLite integrity')
        return dict(rows=n,repeats=repeats,sqlite=sqlite3.sqlite_version,queries=result)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--tasks',type=int,default=6300)
    p.add_argument('--repeats',type=int,default=101)
    a=p.parse_args()
    if not 100<=a.tasks<=50000 or not 5<=a.repeats<=1001: p.error('tasks 100..50000; repeats 5..1001')
    print(json.dumps(benchmark(a.tasks,a.repeats),indent=2))
