import json
import sys
import time
from pathlib import Path
from unittest.mock import patch
import test_pipeline
from orchestrator import workflow,runtime,routing


class Integrity(test_pipeline.unittest.TestCase):
    setUp=test_pipeline.Pipeline.setUp
    trust=test_pipeline.Pipeline.trust

    def check(self,spec):
        path=self.root/'profile.json'
        path.write_text(json.dumps(spec))
        workflow.profile(self.db,1,path)
        wid=workflow.create(self.db,1,'verify')
        runtime.start(self.db,1)
        for _ in range(200):
            if not runtime.alive(self.db,1): break
            time.sleep(.05)
        return self.db.one('SELECT state FROM workflows WHERE id=?',(wid,))[0]

    def test_ignored(self):
        (self.repo/'.gitignore').write_text('input.txt\n')
        path=self.repo/'input.txt'
        spec={'reuse':True,'checks':{'unit':[sys.executable,'-c',"assert open('input.txt').read()=='ok'"]}}
        path.write_text('ok')
        self.assertEqual(self.check(spec),'completed_verified')
        path.write_text('bad')
        self.assertNotEqual(self.check(spec),'completed_verified')
        self.assertEqual(self.db.one('SELECT exit_code FROM jobs ORDER BY started DESC LIMIT 1')[0],1)

    def test_pause(self):
        self.trust()
        wid=workflow.create(self.db,1,'pipeline','test')
        with patch.object(runtime,'start'):
            workflow.pump(self.db,1,self.cfg)
            runtime.control(self.db,1,'pause')
            workflow.pump(self.db,1,self.cfg)
            self.assertEqual(self.db.one('SELECT state FROM workflows')[0],'paused')
            workflow.control(self.db,1,wid,'resume')
            self.assertEqual(self.db.task(1)['status'],'queued')

    def test_stale(self):
        old={'weekly':dict(remaining=0,reset=1),'5h':dict(remaining=1,reset=None)}
        with patch.object(routing,'probe_routes',return_value=[('Gemini Models','gemini',old)]) as probe:
            routing.measured_routes(self.db,self.cfg,self.repo)
            self.assertEqual(probe.call_count,2)
        self.assertIsNotNone(routing.measured_deadline(old,time.time(),3600))

    def test_unrelated(self):
        from orchestrator.evidence import Evidence
        from orchestrator.events import Event
        tid=self.db.create(1,'t')
        self.db.write("INSERT INTO runs(task_id,agent,status,started) VALUES(?,'codex','done',1)",(tid,))
        ev=Evidence(self.db,1,'codex','log')
        with self.db.db:
            ev.record(Event('tool_failed','termux_command','gradle',code=1))
            ev.record(Event('tool_completed','termux_command','status',code=0))
        with self.assertRaises(ValueError): ev.resolve(1,2)

    def test_inputs_logs(self):
        import os
        (self.repo/'.gitignore').write_text('*.cfg\n')
        (self.repo/'build.cfg').write_text('a')
        ext=self.root/'external'
        ext.write_text('a')
        tool=self.root/'compiler'
        tool.write_text('v1')
        spec={'checks':{'unit':[sys.executable,'-c','print(42)']},
              'cache':{'unit':{'files':['build.cfg',str(ext)],'tools':[str(tool)],'env':['BUILD_TEST'],'closed':True}}}
        with patch.dict(os.environ,BUILD_TEST='one'):
            for i in range(7):
                if i==2: ext.write_text('b')
                if i==3: tool.write_text('v2')
                if i==4: os.environ['BUILD_TEST']='two'
                if i==5: (self.repo/'build.cfg').write_text('b')
                if i==6: Path(self.db.one('SELECT stdout_path FROM job_logs ORDER BY rowid DESC')[0]).unlink()
                self.assertEqual(self.check(spec),'completed_verified')
                self.assertEqual(self.db.one('SELECT count(*) FROM jobs')[0],max(1,i))
        spec['checks']['unit'][-1]='print(43)'
        self.check(spec)
        self.assertEqual(self.db.one('SELECT count(*) FROM jobs')[0],7)

    def test_artifact(self):
        (self.repo/'.gitignore').write_text('out.zip\n')
        spec={'checks':{'build':[sys.executable,'-c',"open('out.zip','wb').write(b'good')"]},
              'artifacts':['out.zip'],'reuse':True}
        self.assertEqual(self.check(spec),'completed_verified')
        path=self.repo/'out.zip'
        path.write_bytes(b'bad')
        self.assertEqual(self.check(spec),'completed_verified')
        self.assertEqual(path.read_bytes(),b'good')
        path.write_bytes(b'bad')
        self.assertEqual(json.loads(workflow.report(self.db,2))['artifacts'][0]['current'],False)

    def test_pause_roles(self):
        self.trust()
        for role in ('plan','implement','verify','review','revision','final_verify'):
            with self.subTest(role=role),patch.object(runtime,'start'):
                wid=workflow.create(self.db,1,'pipeline','test')
                self.db.write('UPDATE steps SET role=? WHERE workflow=?',(role,wid))
                workflow.pump(self.db,1,self.cfg)
                tid=self.db.one('SELECT task FROM steps WHERE workflow=?',(wid,))[0]
                workflow.control(self.db,1,wid,'pause')
                workflow.control(self.db,1,wid,'resume')
                self.assertEqual(self.db.task(tid)['status'],'queued')
                workflow.control(self.db,1,wid,'cancel')
                self.assertEqual(self.db.task(tid)['status'],'cancelled')

    def test_unknown(self):
        self.trust()
        with patch.object(runtime,'start'):
            wid=workflow.create(self.db,1,'pipeline','test')
            workflow.pump(self.db,1,self.cfg)
            self.db.write("UPDATE tasks SET status='uncertain',result=2")
            workflow.pump(self.db,1,self.cfg)
            with self.assertRaises(ValueError): workflow.control(self.db,1,wid,'resume')
            workflow.control(self.db,1,wid,'resume',ack='checked local state')
            self.assertEqual(self.db.task(1)['status'],'queued')

    def test_verified_retry(self):
        from orchestrator.events import Event
        from orchestrator.evidence import Evidence
        from orchestrator.tools import Ledger
        from orchestrator.commands import CommandSupervisor
        tid=self.db.create(1,'unit')
        evs=[]
        for index,agent in enumerate(('codex','agy')):
            run=self.db.write("INSERT INTO runs(task_id,agent,status,started) VALUES(?,?,'done',1)",(tid,agent))
            cmd=CommandSupervisor(self.repo,ledger=Ledger(self.root,1,tid,run))
            if index: (self.repo/'pass').touch()
            job=cmd.run([sys.executable,'-c',"import os; assert os.path.isfile('pass')"],self.repo,5)
            ev=Evidence(self.db,run,agent,'log')
            with self.db.db:
                ev.record(Event('tool_completed' if index else 'tool_failed','termux_command','op',
                                code=job['exit_code'],job=job['id']))
            evs.append(ev)
            cmd.close()
        evs[0].resolve(1,2)
        self.assertEqual(self.db.one('SELECT resolution FROM evidence WHERE id=1')[0],'resolved')

    def test_expired_group_fallback(self):
        old={'weekly':dict(remaining=0,reset=1),'5h':dict(remaining=.8,reset=None)}
        self.assertEqual(routing.assess(old,10,10,30,2).availability,'blocked')
        self.assertEqual(routing.assess(old,10,9,30).availability,'blocked')
        self.assertEqual(routing.assess({},10,10,30).availability,'unknown')
        current={'5h':dict(remaining=.8,reset=None)}
        self.assertEqual(routing.assess(current,10,11,30).availability,'available')

    def test_pause_wait(self):
        self.trust()
        with patch.object(runtime,'start'):
            wid=workflow.create(self.db,1,'pipeline','test')
            workflow.pump(self.db,1,self.cfg)
            self.db.write("UPDATE tasks SET status='paused_quota'")
            workflow.control(self.db,1,wid,'pause')
            workflow.control(self.db,1,wid,'resume')
            self.assertEqual(self.db.task(1)['status'],'queued')

    def test_stale_after_exit(self):
        self.trust()
        with patch.object(runtime,'start'):
            wid=workflow.create(self.db,1,'verify')
            workflow.pump(self.db,1,self.cfg)
            step=self.db.one('SELECT * FROM steps')
            self.db.task_status(step['task'],'running')
            self.assertEqual(workflow.verify(self.db,step,self.cfg),0)
            self.db.write('UPDATE tasks SET result=0')
            Path(self.db.one('SELECT stdout_path FROM job_logs')[0]).unlink()
            workflow.pump(self.db,1,self.cfg)
            self.assertNotEqual(self.db.one('SELECT state FROM workflows')[0],'completed_verified')

    def test_live_pause_verification(self):
        profile=self.root/'live.json'
        profile.write_text(json.dumps({'checks':{'slow':[sys.executable,'-c','import time;time.sleep(10)']}}))
        workflow.profile(self.db,1,profile)
        wid=workflow.create(self.db,1,'verify')
        runtime.start(self.db,1)
        for _ in range(100):
            if self.db.one("SELECT id FROM jobs WHERE state='running'"): break
            time.sleep(.05)
        workflow.control(self.db,1,wid,'pause')
        for _ in range(150):
            if not runtime.alive(self.db,1): break
            time.sleep(.05)
        self.assertEqual(self.db.one('SELECT state FROM workflows')[0],'paused')
        self.assertEqual(self.db.one('SELECT state FROM jobs')[0],'cancelled')
        with self.assertRaises(ValueError): workflow.control(self.db,1,wid,'resume')
        workflow.control(self.db,1,wid,'cancel')
        self.assertEqual(self.db.one('SELECT state FROM workflows')[0],'cancelled')
