import errno
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from orchestrator.mcp_server import Tools
from orchestrator.tools import Ledger
from orchestrator.state import State
from orchestrator.joblog import Spool,page


class Logs(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.db=State(self.root)
        self.addCleanup(self.db.close)
        self.db.write('INSERT INTO projects(name,path) VALUES(?,?)',('test',tmp.name))
        self.db.create(1,'test')
        self.db.write("INSERT INTO runs(task_id,agent,started,status) VALUES(1,'codex',1,'running')")
        self.ledger=Ledger(self.root,1,1,1)
        self.tools=Tools(self.root,ledger=self.ledger)
        self.addCleanup(self.tools.close)

    def call(self,name,**args):
        result=self.tools.call(name,args)
        return json.loads(result['content'][0]['text'])

    def test_large(self):
        for n in [70*1024,1024**2,11*1024**2]:
            job=self.call('command_start',command=f"""{sys.executable} -c "import sys;print('x'*{n}+'FINAL_MARKER');print('y'*{n}+'ERR_END',file=sys.stderr)" """)
            self.tools.worker.join(90)
            for name,end in [('stdout','FINAL_MARKER'),('stderr','ERR_END')]:
                data=Ledger(self.root,1,1,1).output(job['id'],name,n)
                self.assertEqual(data['text'],end+'\n')
                self.assertTrue(data['complete'])

    def test_unicode(self):
        path=self.root/'unicode'
        spool=Spool(path,65536)
        data=('ї'*4095+'🙂'+'abc\nTOKEN=private123\n').encode()
        for p in range(0,len(data),7): spool.feed(data[p:p+7])
        spool.close()
        text,n=page(path,0)
        self.assertEqual(n,8190)
        self.assertEqual(text,'ї'*4095)
        text,n=page(path,n)
        self.assertTrue(text.startswith('🙂abc'))
        self.assertNotIn('private123',text)
        with self.assertRaises(ValueError): page(path,8191)

    def test_truncate(self):
        self.ledger.config.update(job_log_bytes=4096)
        job=self.call('termux_command',command=f"""{sys.executable} -c "print('a'*80000+'END')" """)
        result=self.ledger.output(job['id'],'stdout',0)
        self.assertTrue(result['truncated'])
        self.assertFalse(result['complete'])
        self.assertTrue(result['text'].endswith('END\n'))

    def test_disk_full(self):
        with patch.object(Spool,'write',side_effect=OSError(errno.ENOSPC,'full')):
            job=self.call('termux_command',command='printf data')
        output=self.ledger.output(job['id'],'stdout',0)
        self.assertFalse(output['complete'])
        self.assertIn('28',output['log_error'])

    def test_prepared(self):
        import subprocess
        spawn=subprocess.Popen
        def checked(*a,**kw):
            self.assertEqual(self.db.one('SELECT state FROM jobs')[0],'starting')
            return spawn(*a,**kw)
        with patch('subprocess.Popen',side_effect=checked):
            job=self.call('termux_command',command='exit 3')
        self.assertEqual(self.ledger.get(job['id'])['exit_code'],3)

    def test_timeout_cancel(self):
        for cancel in [True,False]:
            job=self.call('command_start',command='sleep 10',timeout=1)
            if cancel: self.call('command_cancel',id=job['id'])
            self.tools.worker.join(5)
            self.assertEqual(self.ledger.get(job['id'])['state'],'cancelled' if cancel else 'timeout')
            self.assertFalse(self.ledger.output(job['id'],'stdout',0)['complete'])

    def test_evidence(self):
        from orchestrator.events import Event,Stream
        from orchestrator.evidence import Evidence
        obs=Evidence(self.db,1,'codex','test')
        stream=Stream('codex')
        with self.db.db:
            for i in range(2001):
                event=Event('tool_completed' if i else 'tool_failed','test · exit='+str(int(not i)),str(i),code=int(not i))
                obs.record(event)
                stream.feed(event)
            obs.record(Event('tool_started','test','pending'))
        self.assertEqual(stream.failures,1)
        self.assertEqual(self.db.one("SELECT count(*) FROM evidence WHERE resolution='unresolved'")[0],1)
        with self.assertRaises(ValueError): obs.resolve(1,2)
        obs.manual(1,'Перевірено вручну')
        from contextlib import closing
        with closing(State(self.root)) as reopened:
            db=reopened.db
            self.assertEqual(db.execute("SELECT resolution FROM evidence WHERE id=1").fetchone()[0],'explicit_manual_resolution')
            self.assertEqual(db.execute("SELECT resolution FROM evidence WHERE call_id='pending'").fetchone()[0],'unknown_outcome')

    def test_quota(self):
        from orchestrator.routing import quota_status,measured_deadline
        from orchestrator.quota import timestamp
        window={'remaining':0,'reset':None}
        self.assertEqual(quota_status(window,10,5,9),'stale')
        self.assertEqual(quota_status(window,10,5,10),'exhausted')
        self.assertLessEqual(measured_deadline({'w':window},10,3600),130)
        self.assertIsNone(window['reset'])
        self.assertEqual(timestamp('2026-12-13T12:00:00Z'),timestamp('2026-12-13T14:00:00+02:00'))

    def test_safe_routes(self):
        from orchestrator.adapters import build
        with self.assertRaises(ValueError): build('agy',dict(command=['agy']),'request',full=False)
        self.assertIn('--ignore-user-config',build('codex',dict(command=['codex']),'request',full=False)[0])

    def test_rotate(self):
        self.ledger.config.update(job_log_bytes=4096,job_log_budget=8192)
        first=self.call('termux_command',command='printf ok')
        self.db.task_status(1,'running')
        self.db.task_status(1,'done')
        self.ledger.task=self.db.create(1,'another')
        self.call('termux_command',command='printf next')
        self.assertEqual(self.db.one('SELECT expired FROM job_logs WHERE job_id=?',(first['id'],))[0],1)

    def test_failed_usage(self):
        from orchestrator.routing import measured_routes
        with patch('orchestrator.routing.probe_routes',return_value=[]):
            self.assertFalse(measured_routes(self.db,dict(quota_ttl=10),self.root))
        self.assertEqual(self.db.one('SELECT status FROM quota_observations')[0],'temporarily_unavailable')
