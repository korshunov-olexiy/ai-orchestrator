import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import json
from orchestrator.state import State
from orchestrator.console import current_project
from orchestrator.engine import load_config
from orchestrator import runtime


class Pipeline(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.repo=self.root/'project'
        subprocess.run(['git','init','-q',self.repo],check=True)
        self.db=State(self.root)
        self.addCleanup(self.db.close)
        self.p=current_project(self.db,self.repo)
        self.cfg=load_config(self.root)
        self.cfg['bridge']['auto_start']=False
        for a,s in self.cfg['agents'].items():
            s['command']=[sys.executable,str(Path(__file__).resolve().parent/'mock_agent.py'),a]
        from fixture_cli import offline
        offline(self.root,self.cfg)
        self.cfg['workflow_routes']={'implement':['agy'],'revision':['agy']}
        (self.root/'config.json').write_text(json.dumps(self.cfg))

    def test_independent(self):
        db=self.db
        db.block('codex',time.time()+180,'manual')
        first=db.create(1,'waiting')
        runtime.submit(db,first,self.cfg,['codex'],True,True,300,detach=True)
        try:
            for _ in range(100):
                if db.one('SELECT next_retry_at FROM schedule WHERE task=1')[0]: break
                time.sleep(.1)
            self.assertEqual(db.task(first)['status'],'paused_quota')
            new=db.create(1,'other')
            self.assertEqual(runtime.submit(db,new,self.cfg,['agy'],True,False,0),0)
            self.assertEqual(db.task(first)['status'],'paused_quota')
        finally:
            runtime.control(db,first,'stop')
            for _ in range(50):
                if not runtime.alive(db,1): break
                time.sleep(.1)

    def trust(self):
        from orchestrator.workflow import profile
        path=self.root/'checks.json'
        path.write_text(json.dumps({'checks':{'unit':[sys.executable,'-c','print(42)']},'reuse':True}))
        profile(self.db,1,path)
        return path

    def pipeline(self,limit=2):
        from orchestrator.workflow import create,report
        self.trust()
        wid=create(self.db,1,'pipeline','Build',limit)
        runtime.start(self.db,1)
        for _ in range(600):
            if not runtime.alive(self.db,1): break
            time.sleep(.1)
        w=self.db.one('SELECT * FROM workflows WHERE id=?',(wid,))
        self.assertNotEqual(w['state'],'running',report(self.db,wid))
        return w

    def test_pipeline(self):
        w=self.pipeline()
        self.assertEqual(w['state'],'completed_verified',w['report'])
        data=json.loads(w['report'])
        self.assertEqual([x['status'] for x in data['checks']],['passed','passed'])
        self.assertNotEqual(*[x['job'] for x in data['checks']])
        self.assertIn('independent',w['report'])

    def test_bound(self):
        from unittest.mock import patch
        with patch.dict(os.environ,MOCK_CODEX='revise'):
            w=self.pipeline(1)
        self.assertEqual((w['state'],w['revisions']),('partial',1),w['report'])

    def test_changed_profile(self):
        from orchestrator.workflow import profile,create
        p=self.trust()
        p.write_text('{}')
        with self.assertRaises(ValueError): profile(self.db,1)
        with self.assertRaises(ValueError): create(self.db,1,'verify',full=False)

    def test_files(self):
        from orchestrator.mcp_server import Tools
        (self.repo/'test.py').write_text('x'*65534+'needle')
        (self.repo/'.gitignore').write_text('ignore.py\n')
        for name in ('.env','ignore.py'): (self.repo/name).write_text('needle')
        os.mkfifo(self.repo/'pipe.py')
        tools=Tools(self.repo,profile='review',binding='new')
        self.addCleanup(tools.close)
        self.assertTrue(tools.execute('project_info',{'run_id':'old'})['isError'])
        for name in ('command_start','termux_command','gh','checkpoint_save'):
            self.assertTrue(tools.execute(name,{'run_id':'new','command':'id'})['isError'])
        res=tools.execute('search_files',dict(query='needle',extension='.py',run_id='new'))
        self.assertEqual(json.loads(res['content'][0]['text'])['items'],['test.py:1 needle'])

    def test_verify_resume_and_invalidation(self):
        from orchestrator.workflow import create,pump
        from unittest.mock import patch
        self.trust()
        wid=create(self.db,1,'verify')
        with patch.object(runtime,'start'):
            pump(self.db,1,self.cfg)
            pump(self.db,1,self.cfg)
        self.assertEqual(self.db.one('SELECT count(*) FROM tasks')[0],1)
        for i in range(2):
            if i:
                (self.repo/'src').write_text('new fingerprint')
                create(self.db,1,'verify')
            runtime.start(self.db,1)
            for _ in range(150):
                if not runtime.alive(self.db,1): break
                time.sleep(.1)
        checks=self.db.all('SELECT * FROM checks')
        self.assertEqual([x['status'] for x in checks],['passed','passed'])
        self.assertNotEqual(checks[0]['fingerprint'],checks[1]['fingerprint'])
        self.assertEqual(self.db.one('SELECT state FROM workflows WHERE id=?',(wid,))[0],'completed_verified')

    def test_history_transfer(self):
        from orchestrator.tools import Ledger
        from orchestrator.mcp_server import Tools
        subprocess.run(['git','-c','user.name=test','-c','user.email=test@example.org','commit','-qm','hello','--allow-empty'],cwd=self.repo,check=True)
        tid=self.db.create(1,'history')
        ledger=Ledger(self.root,1,tid,None)
        a=Tools(self.repo,ledger=ledger)
        b=Tools(self.repo,ledger=ledger)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        res=a.call('git_log',{'background':True})
        key=json.loads(res['content'][0]['text'])['id']
        self.assertTrue(a.transferable)
        a.revoked=True
        a.worker.join(8)
        res=b.call('command_output',{'id':key})
        self.assertIn('hello',res['content'][0]['text'])

    def test_repeated_workflow_request(self):
        from orchestrator.workflow import create
        self.trust()
        key=create(self.db,1,'pipeline','example',request='client')
        self.assertEqual(create(self.db,1,'pipeline','example',request='client'),key)
        with self.assertRaises(ValueError): create(self.db,1,'pipeline','different',request='client')
        self.assertEqual(self.db.one('SELECT count(*) FROM steps')[0],1)

    def test_fresh_step_evidence(self):
        w=self.pipeline()
        self.assertEqual(w['state'],'completed_verified')
        prompt=self.db.one("SELECT prompt FROM task_text JOIN steps s ON task_text.id=s.task WHERE s.role='review'")[0]
        self.assertIn('passed',prompt)
        self.assertIn('fingerprint',prompt)

    def test_cli_default_verify(self):
        self.trust()
        env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(self.root),PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        for _ in range(2):
            p=subprocess.run([sys.executable,'-m','orchestrator','--mode=verify','--request-id','local'],
                             env=env,cwd=self.repo,capture_output=True,text=True,timeout=30)
            self.assertEqual(p.returncode,0,p.stderr+p.stdout)
            self.assertIn('completed_verified',p.stdout)
        self.assertEqual(self.db.one('SELECT count(*) FROM jobs')[0],1)
