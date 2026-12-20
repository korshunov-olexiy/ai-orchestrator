import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from orchestrator.state import State
from orchestrator.tui.services import Workspace
from orchestrator.tui.analytics import report,export,SQL
from scripts.benchmark_performance import seed


class Analytics(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        project=root/'repo'
        subprocess.run(['git','init','-q',str(project)],check=True)
        self.ctx=Workspace(root,project,{},80)
        self.s=State(root)
        self.addCleanup(self.s.close)

    def fixture(self):
        with self.s.db as db:
            db.execute('insert into projects values(1,"demo",?)',(str(self.ctx.path),))
            db.execute('insert into projects values(2,"different","/elsewhere")')
        for pid in (1,1,2):
            self.s.create(pid,'private fixture')
        with self.s.db as db:
            for task in (1,2,3):
                db.execute("update tasks set status='running' where id=?",(task,))
                db.execute("update tasks set status='done' where id=?",(task,))
            for i,(task,status,seconds,origin) in enumerate([
                    (1,'quota',1,'integration_mock'),(1,'success',3,'integration_mock'),
                    (2,'success',20,'local_cli'),(3,'success',2,'integration_mock')],1):
                db.execute("""insert into runs(id,task_id,agent,status,started,finished,model)
                              values(?,?,'codex',?,1,?,'=danger')""",(i,task,status,1+seconds))
                db.execute('insert into execution_provenance(run,observation) values(?,?)',
                           (i,json.dumps({'origin':origin})))
            db.execute('insert into failover_transitions(task,source,destination,destination_started_at) values(1,1,2,2)')
        self.s.event(1,2,'ui.context_updated',json.dumps({'text':'secret prompt','input_tokens':15}))

    def test_groups(self):
        self.fixture()
        rows=report(self.ctx,{})['groups']
        self.assertEqual(len(rows),2)
        remote,fixture=rows
        self.assertIsNone(remote['input_tokens'])
        self.assertEqual(fixture['input_tokens'],15)
        self.assertEqual((fixture['attempts'],fixture['tasks'],fixture['retries']),(2,1,1))
        self.assertEqual((fixture['quota'],fixture['switches']),(1,1))
        self.assertEqual((fixture['median_ms'],fixture['p95_ms']),(2000,3000))
        self.assertFalse(report(self.ctx,{'days':1})['groups'])
        self.assertFalse(report(self.ctx,{'agent':'agy'})['groups'])
        self.assertEqual(report(self.ctx,{'source':'mock'})['groups'],[fixture])

    def test_export(self):
        self.fixture()
        data=report(self.ctx,{})
        for fmt in ('json','csv'):
            out=export(self.ctx,data,fmt)
            text=out.read_text()
            self.assertNotIn('secret prompt',text)
            self.assertNotIn('private fixture',text)
            if fmt=='csv':
                self.assertIn("'=danger",text)
            self.assertEqual(out.stat().st_mode&0o777,0o600)

    def test_empty_large_and_plan(self):
        self.assertFalse(report(self.ctx,{})['groups'])
        seed(self.s.db,6300)
        self.s.write('update projects set path=? where id=1',(str(self.ctx.path),))
        args=dict(project=1,start=0,end=time.time(),agent='',category='',model='',source='')
        plan=[r[3] for r in self.s.all('explain query plan '+SQL,args)]
        self.assertTrue(any('event_cursor' in row for row in plan))
        started=time.monotonic()
        rows=report(self.ctx,{})['groups']
        print('analytics 6300 ms',round((time.monotonic()-started)*1000,2))
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['source'],'unknown')
        self.assertEqual(rows[0]['attempts'],6293)

    def test_unassigned_and_requested(self):
        self.fixture()
        tid=self.s.create(1,'hidden draft')
        from orchestrator.runtime import control
        control(self.s,tid,'stop')
        with self.s.db as db:
            db.execute("insert into events(task_id,created,kind,detail) values(1,0,'routing_capability_decision',?)",
                       (json.dumps({'model':'=danger','reasoning':'high'}),))
        data=report(self.ctx,{})
        self.assertEqual(data['unassigned'],[{'status':'cancelled','total':1}])
        self.assertEqual(sum(r['samples'] for r in data['details'] if r['requested_effort']=='high'),1)
        self.assertFalse(report(self.ctx,{'agent':'codex'})['unassigned'])
        with self.assertRaises(ValueError):
            export(self.ctx,data,'../outside')
