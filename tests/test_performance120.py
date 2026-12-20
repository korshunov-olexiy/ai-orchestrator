"""Regression tests for additive performance indexes and offline profiling."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch

from orchestrator.performance import INDEXES, IdleCache, ensure_indexes
from orchestrator.state import State
from orchestrator import scheduler
from scripts import benchmark_performance, profile_runtime, release_readiness


class PerformanceRegressions(unittest.TestCase):
    def test_query_results_and_plans(self):
        result=benchmark_performance.benchmark(800,5)
        expected={'status_done':'perf_tasks_done','unfinished':'perf_unfinished',
                  'prior_active':'perf_active_conversation','last_checkpoint':'perf_checkpoints_task',
                  'history_sources':'perf_memory_history','rotate_logs':'perf_runs_logs'}
        for name,row in result['queries'].items():
            with self.subTest(query=name):
                self.assertTrue(row['equal'])
                # Plans are measured on this fixture; do not require a timing ratio
                # or exact EXPLAIN syntax across SQLite releases.
                self.assertIn(expected[name], ' '.join(row['after']['plan']))

    def test_additive_migration_preserves_data_and_schema_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with contextlib.closing(State(root)) as state:
                with state.db:
                    for name in INDEXES: state.db.execute('DROP INDEX '+name)
                benchmark_performance.seed(state.db,100)
                before={name:[tuple(r) for r in state.db.execute('SELECT * FROM '+name+' ORDER BY id')]
                        for name in ('tasks','messages','runs','checkpoints','memory_items')}
            for _ in range(2):
                with contextlib.closing(State(root)) as state:
                    self.assertEqual(state.one('PRAGMA user_version')[0],6)
                    self.assertTrue(set(INDEXES).issubset({r[0] for r in state.all("SELECT name FROM sqlite_master WHERE type='index'")}))
                    for name,rows in before.items():
                        self.assertEqual(rows,[tuple(r) for r in state.db.execute('SELECT * FROM '+name+' ORDER BY id')])
                    self.assertEqual(state.one('PRAGMA integrity_check')[0],'ok')
                    self.assertFalse(state.all('PRAGMA foreign_key_check'))
                    self.assertEqual(state.one('SELECT count(*) FROM memory_fts')[0],100)

    def test_partial_index_tracks_active_conversation(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(State(Path(tmp))) as state:
            state.write("INSERT INTO projects VALUES(1,'fixture','/fixture')")
            p=state.create(1,'parent'); c=state.create(1,'child',p)
            for tid in (p,c):
                with state.db:
                    scheduler.schedule(state.db,tid,{'max_attempts':2,'timeout_seconds':5},180)
                    state.db.execute("UPDATE tasks SET status='queued' WHERE id=?",(tid,))
            state.write('INSERT INTO runtime_state VALUES(1,1,\'fixture\',0,0)')
            state.interrupted=False
            # Even if child has higher priority, prior active parent wins.
            state.write('UPDATE schedule SET priority=99 WHERE task=?',(c,))
            self.assertEqual(scheduler.take(state,1)[0]['id'],p)
            state.write("UPDATE tasks SET status='done',result=0 WHERE id=?",(p,))
            self.assertEqual(scheduler.take(state,1)[0]['id'],c)

    def test_idle_cache_one_release_per_interval_and_no_transaction(self):
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE x(a)')
            sql=[]; db.set_trace_callback(sql.append)
            cache=IdleCache(30)
            self.assertFalse(cache.idle(db,100)); self.assertFalse(cache.idle(db,129.9))
            db.execute('BEGIN'); db.execute('INSERT INTO x VALUES(1)')
            self.assertFalse(cache.idle(db,131)); self.assertTrue(db.in_transaction)
            db.commit(); self.assertTrue(cache.idle(db,132)); self.assertFalse(cache.idle(db,999))
            cache.active(); self.assertFalse(cache.idle(db,1000)); self.assertTrue(cache.idle(db,1030))
            self.assertEqual(cache.releases,2)
            self.assertEqual(sum('shrink_memory' in s for s in sql),2)
            self.assertEqual(db.execute('SELECT * FROM x').fetchall(),[(1,)])

    def test_idle_cache_optional_error_is_bounded(self):
        class BadConnection:
            in_transaction=False
            def execute(self,sql): raise sqlite3.OperationalError('fixture')
        cache=IdleCache(0)
        self.assertFalse(cache.idle(BadConnection(),0)); self.assertFalse(cache.idle(BadConnection(),1))
        self.assertEqual((cache.releases,cache.errors),(0,1))
        cache.active(); self.assertFalse(cache.idle(BadConnection(),2)); self.assertEqual(cache.errors,2)

    def test_profile_fields_and_privacy(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(State(Path(tmp))) as state:
            output=io.StringIO()
            already=tracemalloc.is_tracing()
            if not already: tracemalloc.start(1)
            try:
                profile=profile_runtime.Profiler(output,interval=999)
                profile(state); profile(state); profile(state,final=True)
            finally:
                if not already: tracemalloc.stop()
            rows=[json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(len(rows),2); self.assertTrue(rows[-1]['final'])
            self.assertGreaterEqual(rows[-1]['python_current'],0)
            self.assertGreater(rows[-1]['sqlite']['page_size'],0)
            self.assertTrue(all(not Path(x['file']).is_absolute() for x in rows[-1]['top']))
            self.assertEqual(rows[-1]['unfinished'],0)
            self.assertEqual(profile_runtime.proc_memory(-123),dict(rss=None,pss=None,uss=None,swap=None))

    def test_profile_rejected_as_release_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'trace.jsonl'
            from orchestrator.provenance import BUILD
            records=[dict(event='start',elapsed=0,requested=3600,anchor=1,rss_limit=192*1048576,profile_memory=True),
                     dict(event='sample',elapsed=1,rss=100,fds=1,sent=4,done=1,uncertain=0),
                     dict(event='sample',elapsed=3599,rss=100,fds=1,sent=4,done=2,uncertain=0),
                     dict(event='summary',elapsed=3601,load_seconds=3600,summary={'done':2,'failed':1,'cancelled':1},sent=4,errors=1,cancelled=1,anchor_cancelled=True,unexpected=0,uncertain=0,switches=1,deferrals=1),
                     dict(event='passed',elapsed=3602,requested=3600)]
            def write():
                path.write_text(''.join(json.dumps(dict(r,pid=1,identity='fixture',build=BUILD,schema=2))+'\n' for r in records))
            write(); self.assertFalse(release_readiness.sustained(path))
            records[0]['profile_memory']=False; write(); self.assertTrue(release_readiness.sustained(path))
