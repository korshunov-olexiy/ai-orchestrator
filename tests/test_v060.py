import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from orchestrator.gitstate import snapshot
from orchestrator.events import Stream, normalize
from orchestrator.routing import measured_deadline
from orchestrator.engine import context_prompt, load_config
from orchestrator.console import current_project, create_task
from orchestrator.state import State


class Defects(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root/'repo'
        subprocess.run(['git','init','-q',self.repo],check=True)

    def test_fingerprint(self):
        path = self.repo/'a\nb'
        for tracked in (False,True):
            path.write_bytes(b'abc\0')
            if tracked:
                subprocess.run(['git','-C',self.repo,'add','.'],check=True)
            path.write_bytes(b'bbb\0')
            before = snapshot(self.repo)
            path.write_bytes(b'ccc\0')
            self.assertNotEqual(before,snapshot(self.repo))
            self.assertFalse(before['incomplete'])
        path.unlink()
        deleted = snapshot(self.repo)
        path.symlink_to('nowhere')
        self.assertNotEqual(deleted,snapshot(self.repo))

    def test_stream_unicode(self):
        s = Stream('codex')
        text = 'ї🙂'*60000
        delta = {'type':'response.output_text.delta','item_id':'m','event_id':'1','delta':text}
        final = {'type':'item.completed','item':{'id':'m','type':'agent_message','text':text+'!'}}
        output = ''.join(s.feed(normalize('codex',e)) for e in (delta,delta,final,final))
        self.assertEqual(output+s.flush(),text+'!\n')

    def test_expired(self):
        self.assertEqual(measured_deadline({'weekly':dict(remaining=0,reset=5)},10,300),130)

    def test_original(self):
        state = State(self.root)
        self.addCleanup(state.close)
        project = current_project(state,self.repo)
        original = 'Use password=fixture123 in the test'
        task = create_task(state,project,original,load_config(self.root))
        self.assertIn(original,context_prompt(state,state.task(task),{},'codex',4000))

    def test_database(self):
        from orchestrator.memory import recall, remember
        import sqlite3
        db=State(self.root)
        self.addCleanup(db.close)
        pid=current_project(db,self.repo)['id']
        tid=db.create(pid,'initial',request='key')
        self.assertEqual(tid,db.create(pid,'initial',request='key'))
        db.session(tid,'codex','sample')
        child=db.create(pid,'password=fixture123',tid)
        self.assertEqual(db.one('SELECT count(*) FROM native_sessions')[0],1)
        self.assertEqual(db.one('SELECT count(*) FROM messages')[0],2)
        self.assertFalse(recall(db,pid,'fixture123'))
        item=remember(db,pid,'decision','apple')
        changes=db.db.total_changes
        self.assertTrue(recall(db,pid,'apple'))
        self.assertEqual(db.db.total_changes,changes)
        remember(db,pid,'decision','banana',replaces=item)
        self.assertFalse(recall(db,pid,'apple'))
        self.assertTrue(recall(db,pid,'banana'))
        with self.assertRaises(sqlite3.IntegrityError): db.task_status(child,'done')
        self.assertFalse(db.all('PRAGMA foreign_key_check'))
        self.assertEqual(db.one('PRAGMA integrity_check')[0],'ok')


class Supervisor(unittest.TestCase):
    def setUp(self):
        import os,sys
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.repo=root/'git'
        subprocess.run(['git','init','-q',self.repo],check=True)
        self.state=State(root/'home')
        self.addCleanup(self.state.close)
        self.pid=current_project(self.state,self.repo)['id']
        self.cfg=load_config(self.state.root)
        for name,spec in self.cfg['agents'].items():
            spec['command']=[sys.executable,str(Path(__file__).parent/'mock_agent.py'),name]
            spec['env']={'MOCK_CODEX':'brief'}
        (self.state.root/'config.json').write_text(json.dumps(self.cfg))
        self.env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(self.state.root),
                      PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        self.cmd=[sys.executable,'-m','orchestrator']

    def call(self,*args,expected=0):
        result=subprocess.run(self.cmd+list(args),env=self.env,cwd=self.repo,capture_output=True,text=True,timeout=25)
        self.assertEqual(result.returncode,expected,result.stderr+result.stdout)
        return result.stdout

    def test_detach(self):
        self.call('start','first','--detach','--request-id','abc')
        self.assertEqual(json.loads(self.call('status','--json'))[0]['status'],'running')
        self.call('start','first','--detach','--request-id','abc')
        self.assertEqual(self.call('attach','1').count('ORCHESTRATOR_STATUS: DONE'),1)
        self.assertEqual(self.state.one('SELECT count(*) FROM runs')[0],1)

    def test_quota_control(self):
        self.state.block('codex',time.time()+600,'manual')
        self.call('start','wait','--fallback','none','--detach')
        self.call('pause','1')
        self.call('attach','1',expected=2)
        self.assertEqual(self.state.task(1)['status'],'paused')
        self.call('quota','clear','all')
        self.call('resume','1')
        self.assertEqual(self.state.task(1)['status'],'done')

    def test_kill(self):
        import os,signal
        self.call('start','wait','--detach')
        for _ in range(150):
            if self.state.one('SELECT pid FROM runs WHERE pid IS NOT NULL'): break
            time.sleep(.04)
        else: self.fail('no agent')
        worker=self.state.one('SELECT pid FROM runtime_state')[0]
        os.kill(worker,signal.SIGKILL)
        time.sleep(1.5)
        self.call('runtime','start')
        self.assertEqual(self.state.task(1)['status'],'interrupted')
        self.assertEqual(self.state.one('SELECT count(*) FROM runs')[0],1)

    def test_jobs_persist(self):
        from orchestrator.tools import Ledger
        from orchestrator.mcp_server import Tools
        db=self.state
        task=db.create(self.pid,'job')
        run=db.write("INSERT INTO runs(task_id,agent,started,status) VALUES(?,'codex',?,'running')",(task,time.time()))
        ledger=Ledger(db.root,self.pid,task,run)
        tools=Tools(self.repo,ledger=ledger)
        self.addCleanup(tools.close)
        def call(t,name,**params):
            answer=t.call(name,params)
            self.assertFalse(answer['isError'],answer)
            return json.loads(answer['content'][0]['text'])
        job=call(tools,'command_start',command='printf abcdef; printf err >&2')
        tools.worker.join(5)
        tools.close()
        other=Tools(self.repo,ledger=Ledger(db.root,self.pid,task,run))
        self.addCleanup(other.close)
        self.assertEqual(call(other,'command_output',id=job['id'],offset=3)['text'],'def')
        self.assertEqual(call(other,'command_output',id=job['id'],stream='stderr')['text'],'err')
        with self.assertRaises(ValueError): Ledger(db.root,self.pid+1,task,run).get(job['id'])
        (self.repo/'link').symlink_to(db.root)
        for path in ('../home/config.json','link/config.json','/etc/passwd'):
            self.assertTrue(other.call('read_file',{'path':path})['isError'])
        self.assertTrue(call(other,'checkpoint_save')['fingerprint'])

    def test_quota_refresh(self):
        from unittest.mock import patch
        from orchestrator.routing import measured_routes,quota_status
        old=[('group','model',{'weekly':dict(remaining=0,reset=2)})]
        new=[('group','model',{'weekly':dict(remaining=1,reset=None)})]
        with patch('orchestrator.routing.probe_routes',side_effect=[old,new]) as probe:
            self.assertEqual(measured_routes(self.state,self.cfg,self.repo),new)
            self.assertEqual(probe.call_count,2)
        self.assertEqual(quota_status(dict(remaining=1),1,5,10),'stale')
        self.assertEqual([r[0] for r in self.state.all('SELECT status FROM quota_observations')],['expired','available'])

    def offline_codex(self):
        from fixture_cli import offline
        offline(self.state.root,self.cfg)
        self.cfg['bridge']['auto_start']=False
        (self.state.root/'config.json').write_text(json.dumps(self.cfg))

    def test_review(self):
        self.offline_codex()
        self.call('start','implement')
        self.call('review','1')
        self.assertEqual([tuple(row) for row in self.state.all('SELECT agent,full_access FROM runs ORDER BY id')],
                         [('codex',1),('codex',0)])
        self.assertEqual(self.state.one("SELECT count(*) FROM messages WHERE role='review'")[0],1)
        self.call('review','2',expected=1)

    def test_queue(self):
        from orchestrator import runtime
        db=self.state
        a=db.create(self.pid,'first')
        b=db.create(self.pid,'second',a)
        for tid in (a,b):
            runtime.submit(db,tid,self.cfg,['codex'],True,False,0,detach=True)
        self.call('attach',str(b))
        runs=db.all('SELECT started,finished FROM runs ORDER BY id')
        self.assertEqual(len(runs),2)
        self.assertLessEqual(runs[0]['finished'],runs[1]['started'])
        self.assertEqual(db.one('SELECT count(*) FROM native_sessions')[0],1)

    def test_old_database_untouched(self):
        import sys
        root=self.repo.parent
        home=root/'other'
        home.mkdir()
        archive=home/'orchestrator.db'
        archive.write_bytes(b'old data')
        config=home/'config.json'
        config.write_bytes(b'{}\n')
        script=Path(__file__).resolve().parents[1]/'scripts/deploy.py'
        for _ in range(2):
            subprocess.run([sys.executable,script,'--home',home,'--bin-dir',root/'bin'],
                           stdout=subprocess.PIPE,check=True)
        self.assertEqual(archive.read_bytes(),b'old data')
        self.assertEqual(config.read_bytes(),b'{}\n')
        self.assertTrue((home/'state-v6/runtime.db').is_file())

    def test_split_unicode(self):
        from orchestrator.engine import stream_updates
        path=self.repo/'stream'
        text='я'*145000
        raw=json.dumps({'type':'item.completed','item':{'type':'agent_message','text':text}},
                       ensure_ascii=False).encode()
        path.write_bytes(raw+b'\n')
        progress={}
        pos,pending=stream_updates(path,'codex',0,b'',False,progress)
        self.assertTrue(pending)
        stream_updates(path,'codex',pos,pending,False,progress,True)
        self.assertEqual(progress['response'],text)

    def test_sensitive_handoff(self):
        from orchestrator.engine import run_task
        db=self.state
        t=db.create(self.pid,'Use password=fixture123 in the test')
        self.cfg['agents']['codex']['env']['MOCK_CODEX']='quota'
        self.assertEqual(run_task(db,t,self.cfg,['codex','agy'],auto_wait=False),2)
        self.assertEqual(db.task(t)['status'],'paused')
        self.assertEqual(db.one("SELECT count(*) FROM runs WHERE agent='agy'")[0],0)
        self.assertFalse(db.one("SELECT rowid FROM memory_fts WHERE memory_fts MATCH 'fixture123'"))

    def test_cancel_worker(self):
        self.call('start','task','--detach')
        self.call('stop','1')
        self.call('attach','1',expected=2)
        self.assertEqual(self.state.task(1)['status'],'cancelled')

    def test_safe_files(self):
        from orchestrator.mcp_server import Tools
        tools=Tools(self.repo,safe=True)
        self.addCleanup(tools.close)
        for name in ('read_file','list_files','command_start','memory_search','git_diff'):
            self.assertTrue(tools.call(name,{})['isError'])

    def test_recover_queue(self):
        self.offline_codex()
        db=self.state
        tid=db.create(self.pid,'recover')
        options=dict(order=['codex'],full=False,auto_wait=False,wait_seconds=0,
                     fresh=False,ack_interrupted=False,settings={})
        db.write("UPDATE tasks SET status='queued',options=? WHERE id=?",(json.dumps(options),tid))
        self.call('runtime','start')
        self.call('attach',str(tid))
        self.assertEqual(db.task(tid)['status'],'done')
        self.assertEqual(db.one('SELECT count(*) FROM runs')[0],1)
