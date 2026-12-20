import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator import mcp
from orchestrator.adapters import parse
from orchestrator.cli import parser
from orchestrator.console import interactive,current_project,create_task,follow_up
from orchestrator.engine import load_config,run_task,context_prompt,recover_stale
from orchestrator.events import clean,normalize,Stream
from orchestrator.mcp_server import Tools,dispatch
from orchestrator.routing import parse_models,models_for
from orchestrator.quota import parse_usage
from orchestrator.state import State,lock

SOURCE=Path(__file__).resolve().parents[1]


class EventTests(unittest.TestCase):
    def test_delta_repeat(self):
        stream=Stream('agy')
        events=[{'event':'step_update','step_update':{'step_index':1,'step_type':'agent_response','text_delta':x}}
                for x in ['те','кст','\n']]
        events.append({'event':'result','result':{'response':'текст\n'}})
        self.assertEqual(''.join(stream.feed(normalize('agy',e)) for e in events)+stream.flush(),'текст\n')

    def test_codex_delta(self):
        stream=Stream('codex')
        records=[{'type':'agent_message.delta','delta':'abc'},
                 {'type':'item.completed','item':{'type':'agent_message','text':'abcdef'}}]
        self.assertEqual(''.join(stream.feed(normalize('codex',x)) for x in records),'abcdef\n')

    def test_mcp_details(self):
        event=normalize('agy',{'event':'step_update','step_update':{'step_type':'tool','state':'DONE',
            'tool_info':{'parameters':{'ServerName':'ai-termux','ToolName':'gh','Arguments':{'arg':'hidden'}},
                         'output':'{"exit_code":7}'}}})
        self.assertIn('ai-termux.gh',event.text)
        self.assertIn('exit=7',event.text)
        self.assertNotIn('hidden',event.text)
        self.assertEqual(event.kind,'tool_failed')
        event=normalize('codex',{'type':'item.completed','item':{'type':'mcp_tool_call','server':'s','tool':'t'}})
        self.assertNotIn('exit',event.text)

    def test_diagnostics(self):
        for message,kind in [('connection reset','network'),('model unavailable','model_unavailable'),
                             ('session corrupt','invalid_session'),('MCP startup failed','mcp_error')]:
            self.assertEqual(parse('agy',[],message,1).kind,kind)
        self.assertEqual(parse('codex',[],'',-9).kind,'crash')
        self.assertEqual(parse('codex',['user says quota exceeded'],'',1).kind,'error')
        self.assertGreater(parse('agy',[],'HTTP 429 retry-after: 30',1).reset_at,time.time())

    def test_redaction(self):
        for prefix in ('Bearer ','--password ','TOKEN=','api_key: ','Authorization: Bearer '):
            self.assertNotIn('sensitive',clean(prefix+'sensitive'))

    def test_disabled_bucket(self):
        data={'groups':[{'name':'g','buckets':[{'window':'weekly','remaining_fraction':0},{'window':'5h','disabled':True}]}]}
        windows=parse_usage('ERROR: logging before google.Init\n'+json.dumps(data))[0][1]
        self.assertIsNone(windows['5h']['remaining'])
        self.assertEqual(windows['weekly']['remaining'],0)

    def test_long_final(self):
        stream=Stream('agy')
        body='рядок '*6000
        record={'event':'step_update','step_update':{'step_type':'agent_response','text_delta':body}}
        out=stream.feed(normalize('agy',record))
        out+=stream.feed(normalize('agy',{'event':'result','result':{'response':body}}))
        self.assertEqual((out+stream.flush()).strip(),body.strip())

    def test_model_cache(self):
        self.assertEqual(parse_models('{"models":[{"id":"gemini-a"}]}'),['gemini-a'])
        with tempfile.TemporaryDirectory() as d,patch('orchestrator.routing.probe_agy') as probe:
            probe.return_value=subprocess.CompletedProcess([],0,'claude-test name')
            cfg=load_config(Path(d))
            for _ in range(2): self.assertEqual(models_for(cfg,d,d),['claude-test'])
            self.assertEqual(probe.call_count,1)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.repo=self.root/'repo'
        subprocess.run(['git','init','-q',str(self.repo)],check=True)
        self.state=State(self.root/'runtime')
        self.addCleanup(self.state.close)
        self.project=current_project(self.state,str(self.repo))
        self.cfg=load_config(self.state.root)
        for agent,spec in self.cfg['agents'].items():
            spec['command']=[sys.executable,str(SOURCE/'tests/mock_agent.py'),agent]
        self.tid=create_task(self.state,self.project,'original requirement',self.cfg)
        self.tools=Tools(self.repo,audit=self.root/'audit')
        self.addCleanup(self.tools.close)

    def call(self,name,**args):
        return json.loads(self.tools.call(name,args)['content'][0]['text'])

    def test_cancel(self):
        job=self.call('termux_command',command='printf ready; sleep 20',background=True)
        for _ in range(40):
            status=self.call('command_status',id=job['id'])
            if status['tail']: break
            time.sleep(.05)
        self.assertEqual(status['tail'],'ready')
        self.assertIn('error',self.call('termux_command',command='true'))
        self.assertEqual(self.call('command_cancel',id=job['id'])['state'],'cancelled')
        self.assertNotIn('sleep', (self.root/'audit').read_text())

    def test_background_timeout(self):
        job=self.call('termux_command',command='sleep 20',timeout=1,background=True)
        self.tools.worker.join(5)
        self.assertEqual(self.call('command_status',id=job['id'])['state'],'timeout')

    def test_safe_dispatch(self):
        safe=Tools(self.repo,True)
        for name in ('gh','termux_command','command_status','command_cancel'):
            self.assertTrue(safe.call(name,{'command':'touch unexpected'})['isError'])
        self.assertFalse((self.repo/'unexpected').exists())
        self.assertFalse(safe.call('git_status',{})['isError'])
        self.assertIn('error',dispatch(safe,{'jsonrpc':'2.0','method':'ping','id':[]}))

    def test_port_conflict(self):
        with patch.object(mcp,'port_busy',return_value=True):
            for full in (True,False):
                with self.assertRaises(RuntimeError),mcp.managed(self.root,self.cfg,self.repo,full): pass

    def test_console_continuity(self):
        args=parser().parse_args(['start','--path',str(self.repo)])
        out=io.StringIO()
        (self.state.root/'config.json').write_text(json.dumps(self.cfg))
        with patch('os.isatty',return_value=True),patch('builtins.input',side_effect=[
                '/agent agy','/continue','more\\','details','/context','/checkpoint','/logs','/quit'
        ]),contextlib.redirect_stdout(out):
            interactive(self.state,self.cfg,args,['codex','agy'])
        rows=self.state.all('SELECT r.agent,n.session_id,r.log_dir FROM runs r JOIN native_sessions n ON n.id=r.native_id ORDER BY r.id')
        self.assertEqual([r[0] for r in rows],['agy','agy'])
        self.assertEqual(rows[0][1],rows[1][1])
        prompt=(Path(rows[1][2])/'prompt.txt').read_text()
        self.assertIn('more\ndetails',prompt)
        self.assertNotIn('original requirement',prompt)
        self.assertEqual(out.getvalue().count('ORCHESTRATOR_STATUS: DONE'),2)
        self.assertNotIn('\x1b',out.getvalue())

    def test_retry(self):
        with patch.dict(os.environ,MOCK_CODEX='network_once'):
            self.assertEqual(run_task(self.state,self.tid,self.cfg,['codex']),0)
        self.assertEqual([r[0] for r in self.state.all('SELECT status FROM runs ORDER BY id')],['network','success'])

    def test_no_replay(self):
        with patch.dict(os.environ,MOCK_CODEX='uncertain'):
            self.assertEqual(run_task(self.state,self.tid,self.cfg,['codex']),2)
        self.assertEqual(self.state.one('SELECT count(*) FROM runs')[0],1)

    def test_crash_and_invalid(self):
        for mode in ('crash','invalid_session'):
            with patch.dict(os.environ,MOCK_CODEX=mode):
                self.assertEqual(run_task(self.state,self.tid,self.cfg,['codex','agy']),1)
                self.assertEqual(self.state.one('SELECT status FROM runs ORDER BY id DESC')[0],mode)

    def test_model_rejection(self):
        routes=json.dumps({'groups':[{'name':family,'buckets':[{'window':w,'remaining_fraction':1} for w in ('weekly','5h')]} for family in self.cfg['agy_model_preferences']]})
        with patch.dict(os.environ,MOCK_AGY='reject',MOCK_ROUTES=routes):
            self.assertEqual(run_task(self.state,self.tid,self.cfg,['agy'],auto_wait=False),0)
        self.assertEqual([r[0] for r in self.state.all('SELECT status FROM runs ORDER BY id')],['model_unavailable','success'])

    def test_interrupted_supervisor(self):
        root=self.state.root
        (root/'config.json').write_text(json.dumps(self.cfg))
        env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(root),MOCK_CODEX='brief')
        with subprocess.Popen([sys.executable,'-m','orchestrator','resume','1'],env=env,stdout=subprocess.DEVNULL) as proc:
            for _ in range(100):
                if self.state.one('SELECT id FROM runs WHERE pid IS NOT NULL'): break
                time.sleep(.05)
            proc.kill()
        time.sleep(1.5)
        for _ in range(100):
            if self.state.task(1)['result'] is not None: break
            time.sleep(.1)
        self.assertEqual(self.state.task(1)['status'],'done')
        self.assertEqual(self.state.one('SELECT count(*) FROM runs')[0],1)

    def test_deploy_busy(self):
        with lock(self.state.root):
            proc=subprocess.run([sys.executable,'scripts/deploy.py','--home',str(self.state.root),'--bin-dir',str(self.root/'bin')],capture_output=True)
        self.assertNotEqual(proc.returncode,0)
        self.assertFalse((self.state.root/'current').exists())

    def test_signals_preserve_session(self):
        root=self.state.root
        (root/'config.json').write_text(json.dumps(self.cfg))
        for sig in (signal.SIGINT,signal.SIGTERM):
            task=follow_up(self.state,self.project,'pause',self.cfg,self.tid)
            env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(root),MOCK_CODEX='sleep')
            with subprocess.Popen([sys.executable,'-m','orchestrator','resume',str(task)],env=env,stdout=subprocess.DEVNULL) as proc:
                try:
                    for _ in range(120):
                        if self.state.one('SELECT * FROM runs WHERE native_id IS NOT NULL AND task_id=?',(task,)): break
                        time.sleep(.05)
                    worker=self.state.one('SELECT pid FROM runtime_state')[0]
                    os.kill(worker,sig)
                    self.assertEqual(proc.wait(timeout=8),130)
                finally:
                    if proc.poll() is None: proc.terminate()
            self.assertEqual(self.state.task(task)['status'],'interrupted')
            self.assertIsNotNone(self.state.one('SELECT * FROM sessions WHERE task_id=?',(task,)))
            self.state.task_status(task,'cancelled')

    def test_quota_reset_wait(self):
        self.state.block('codex',time.time()+.4,'quota')
        self.assertEqual(run_task(self.state,self.tid,self.cfg,['codex'],wait_seconds=3),0)
        self.assertEqual(self.state.task(self.tid)['status'],'done')

    def test_incomplete_tool_blocks_switch(self):
        with patch.dict(os.environ,MOCK_CODEX='lost_tool'):
            self.assertEqual(run_task(self.state,self.tid,self.cfg,['codex','agy']),130)
        self.assertEqual(self.state.task(self.tid)['status'],'interrupted')
        self.assertEqual(self.state.one('SELECT count(*) FROM runs')[0],1)

    def test_safe_skips_hook(self):
        self.cfg['bridge']['auto_start']=False
        from fixture_cli import offline
        offline(self.state.root,self.cfg)
        self.cfg['preflight']=[['touch','unexpected']]
        self.assertEqual(run_task(self.state,self.tid,self.cfg,['codex'],full=False),0)
        self.assertFalse((self.repo/'unexpected').exists())

    def test_context_bound(self):
        tid=self.tid
        for i in range(6):
            tid=follow_up(self.state,self.project,str(i)+'a'*500,self.cfg,tid)
        prompt=context_prompt(self.state,self.state.task(tid),{'status':'x'*8000},'agy',4000)
        self.assertLessEqual(len(prompt),4000)
        self.assertIn('original requirement',prompt)
        self.assertIn('5'+'a'*500,prompt)
