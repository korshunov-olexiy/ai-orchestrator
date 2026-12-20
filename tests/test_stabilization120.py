"""Endurance invariants and fail-closed release evidence; no provider calls."""
import contextlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from orchestrator import provenance, runtime, scheduler
from orchestrator.console import current_project
from orchestrator.engine import load_config
from orchestrator.state import State
from scripts import persistent, release_readiness as rr


class EnduranceRegressions(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name); self.state=State(self.root/'runtime'); self.addCleanup(self.state.close)
        repo=self.root/'repo'; subprocess.run(['git','init','-q',repo],check=True)
        self.project=current_project(self.state,repo)['id']; self.cfg=load_config(self.state.root)
        self.anchor=self.state.create(self.project,'parked')
        with patch.object(runtime,'start'),patch.object(runtime,'say'):
            runtime.submit(self.state,self.anchor,self.cfg,['agy'],True,True,180,detach=True)
        persistent.park_anchor(self.state,self.anchor)

    def test_clock_jump_does_not_dispatch_anchor(self):
        self.state.write('INSERT INTO runtime_state VALUES(?,?,?,0,?)',(self.project,1,'fixture',time.time()))
        self.state.interrupted=False
        with patch.object(scheduler.time,'time',return_value=time.time()+86400):
            task,delay=scheduler.take(self.state,self.project)
        self.assertIsNone(task); self.assertEqual(delay,2)
        persistent.stop_anchor(self.state,self.anchor)
        self.assertEqual(scheduler.take(self.state,self.project),(None,0))
        self.assertIsNone(self.state.one('SELECT 1 FROM runtime_state'))

    def test_terminal_anchor_is_diagnostic_failure_not_pass(self):
        self.state.write("UPDATE tasks SET status='failed',result=1,reason='fixture' WHERE id=?",(self.anchor,))
        with self.assertRaisesRegex(RuntimeError,'anchor invariant violated.*fixture'):
            persistent.stop_anchor(self.state,self.anchor)
        self.assertEqual(self.state.task(self.anchor)['status'],'failed')

    def test_anchor_schedule_and_run_invariants(self):
        self.state.write('UPDATE schedule SET next_retry_at=0 WHERE task=?',(self.anchor,))
        with self.assertRaisesRegex(RuntimeError,'anchor invariant'): persistent.check_anchor(self.state,self.anchor)
        persistent.park_anchor(self.state,self.anchor)
        self.state.write("INSERT INTO runs(task_id,agent,status,started) VALUES(?,'agy','success',1)",(self.anchor,))
        with self.assertRaisesRegex(RuntimeError,'anchor invariant'): persistent.check_anchor(self.state,self.anchor)

    def test_cancel_fixture_dependency_blocks_dispatch(self):
        tid=self.state.create(self.project,'cancel fixture')
        def scheduled(db,task,cfg,wait,priority=0,**kw):
            return scheduler.schedule(db,task,cfg,wait,priority,dependency=self.anchor,**kw)
        with patch.object(runtime,'start'),patch.object(runtime,'say'),patch.object(runtime,'schedule',scheduled):
            runtime.submit(self.state,tid,self.cfg,['agy'],True,True,180,detach=True)
        self.state.write('INSERT INTO runtime_state VALUES(?,?,?,0,?)',(self.project,1,'fixture',time.time()))
        self.state.interrupted=False
        self.assertEqual(scheduler.take(self.state,self.project),(None,2))
        runtime.control(self.state,tid,'stop')
        self.assertEqual(self.state.task(tid)['status'],'cancelled')
        self.assertIsNone(self.state.one('SELECT 1 FROM runs WHERE task_id=?',(tid,)))

    def test_readiness_rejects_short_or_inconsistent_trace(self):
        path=self.root/'trace'
        def trace():
            return [dict(event='start',elapsed=0,requested=3600,anchor=1,rss_limit=192*1048576),
                    dict(event='sample',elapsed=2,rss=50000,fds=8,sent=4,done=1,uncertain=0),
                    dict(event='sample',elapsed=3599,rss=50000,fds=8,sent=4,done=2,uncertain=0),
                    dict(event='summary',elapsed=3602,load_seconds=3600,summary={'done':2,'failed':1,'cancelled':1},sent=4,errors=1,cancelled=1,anchor_cancelled=True,unexpected=0,uncertain=0,switches=1,deferrals=1),
                    dict(event='passed',elapsed=3603,requested=3600)]
        def check(rows):
            path.write_text(''.join(json.dumps(dict(row,pid=1,identity='fixture',build=provenance.BUILD,schema=2))+'\n' for row in rows))
            return rr.sustained(path)
        self.assertTrue(check(trace()))
        for index,field,value in [(3,'load_seconds',20),(3,'anchor_cancelled',False),(3,'sent',5),(3,'errors',0),(1,'rss',999999999),(2,'done',0),(4,'requested',20),(3,'unexpected',1),(2,'uncertain',1)]:
            rows=trace(); rows[index][field]=value
            with self.subTest(field=field): self.assertFalse(check(rows))
        self.assertFalse(check(trace()[:-1])); self.assertFalse(check(trace()+[dict(event='stopped',elapsed=3604)]))
        path.write_text('{'); self.assertFalse(rr.sustained(path))
