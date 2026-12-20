"""Beta.3 model capability registry; no real model requests."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from orchestrator import model_registry as m, intelligent, routing, usage
from orchestrator.engine import load_config, run_task
from orchestrator.state import State
from orchestrator.cli import main


def entry(name='gpt-fixture', efforts=('low','medium','high','xhigh'), default=True):
    return {'id':name,'model':name,'isDefault':default,'hidden':False,'defaultReasoningEffort':'medium',
            'supportedReasoningEfforts':[{'reasoningEffort':v,'description':'ignore'} for v in efforts],
            'inputModalities':['text','image']}


class RegistryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name); self.root=self.base/'runtime'; self.cwd=self.base/'repo'; self.cwd.mkdir()
        self.cfg=load_config(self.root); self.cfg['routing_policy']['mode']='adaptive'
        self.catalog={'data':[entry(),entry('alternate',('medium','high'),False)],'configured_model':None,'configured_effort':'medium'}
    def store(self):
        with patch.object(usage,'codex_limits',return_value=self.catalog) as call:
            result=m.refresh(self.root,self.cfg,'codex',self.cwd)
            self.assertTrue(call.call_args.kwargs['catalog'])
        return result
    def test_classify_and_cap(self):
        samples={'Translate README':'simple','Implement search':'standard','Audit security':'complex','Fix race condition and migration; implement tests':'critical','hello':'unknown'}
        for prompt,wanted in samples.items():
            with self.subTest(prompt=prompt): self.assertEqual(m.classify_task(prompt)['complexity'],wanted)
        row=m.parse_codex([entry()])[0]
        for level,effort in [('simple','low'),('standard','medium'),('complex','high'),('critical','high'),('unknown',None)]:
            self.assertEqual(m.choose_effort({'complexity':level},row),effort)
        self.assertEqual(m.choose_effort({'complexity':'critical'},row,'xhigh'),'xhigh')
        self.assertIsNone(m.choose_effort({'complexity':'simple'},m.parse_codex([entry(efforts=('high',))])[0]))
    def test_sensitive_and_unknown(self):
        with patch('orchestrator.memory.sensitive',return_value=True):
            profile=m.classify_task('private')
        self.assertEqual(profile['complexity'],'unknown'); self.assertEqual(profile['signals'],[])
        with patch.object(m,'refresh',side_effect=AssertionError('probe')):
            self.assertIsNone(m.codex_plan(self.root,self.cfg,self.cwd,profile))
    def test_catalog_validation(self):
        hidden=entry('hidden'); hidden['hidden']=True
        self.assertEqual([x.model for x in m.parse_codex([entry(),hidden])],['gpt-fixture'])
        for bad in ([entry(),entry()], [entry('--bad')], ['invalid']):
            with self.assertRaises(ValueError): m.parse_codex(bad)
        row=m.parse_codex([entry(efforts=('medium','unknown'))])[0]
        self.assertEqual(row.efforts,('medium',)); self.assertEqual(row.modalities,('text','image'))
    def test_cache_scope_ttl_and_config(self):
        data=self.store(); self.assertEqual(len(m.cached(self.root,self.cfg,'codex',self.cwd)['models']),2)
        self.assertIsNone(m.cached(self.root,self.cfg,'codex',self.cwd,now=data['observed_at']+901))
        with patch.dict(os.environ,{'CODEX_HOME':str(self.base/'other')}):
            self.assertIsNone(m.cached(self.root,self.cfg,'codex',self.cwd))
        (self.cwd/'.codex').mkdir(); (self.cwd/'.codex/config.toml').write_text('model="alternate"')
        self.assertIsNone(m.cached(self.root,self.cfg,'codex',self.cwd))
    def test_scope_change_during_probe(self):
        with patch.object(m,'scope',side_effect=['old','new']),patch.object(usage,'codex_limits',return_value=self.catalog):
            with self.assertRaises(ValueError): m.refresh(self.root,self.cfg,'codex',self.cwd)
        self.assertFalse(m._cache(self.root,'codex').exists())
    def test_manual_model_and_extra_args_win(self):
        profile=m.classify_task('Implement search'); self.store()
        with patch.object(m,'refresh',side_effect=AssertionError('probe')):
            self.assertIsNone(m.codex_plan(self.root,self.cfg|{'codex_model':'manual'},self.cwd,profile))
            self.cfg['agents']['codex']['extra_args']=['-c','model_reasoning_effort="low"']
            self.assertIsNone(m.codex_plan(self.root,self.cfg,self.cwd,profile))
    def test_preferences_and_native_model(self):
        profile=m.classify_task('Audit security'); self.store()
        self.cfg['routing_policy']['model_preferences']={'codex':{'complex':['not-advertised','alternate']}}
        plan=m.codex_plan(self.root,self.cfg,self.cwd,profile,discover=False)
        self.assertEqual((plan['model'],plan['reasoning']),('alternate','high'))
        self.catalog['configured_model']='gpt-fixture'; self.store()
        self.assertEqual(m.codex_plan(self.root,self.cfg,self.cwd,profile)['model'],'gpt-fixture')
        self.catalog['configured_model']='not-advertised'; self.store()
        self.assertIsNone(m.codex_plan(self.root,self.cfg,self.cwd,profile))
    def test_failed_or_disabled_no_override(self):
        profile=m.classify_task('Implement search')
        with patch.object(m,'refresh',side_effect=TimeoutError('probe')):
            self.assertIsNone(m.codex_plan(self.root,self.cfg,self.cwd,profile))
        self.cfg['routing_policy']['auto_reasoning']=False
        with patch.object(m,'refresh',side_effect=AssertionError('probe')):
            self.assertIsNone(m.codex_plan(self.root,self.cfg,self.cwd,profile))
    def test_policy_validation(self):
        for policy in ({'auto_reasoning':1},{'max_reasoning':'ultra'},{'model_preferences':{'agy':{'critical':['--bad']}}}):
            with self.assertRaises(ValueError): intelligent.validate_policy(policy)
    def test_agy_preserves_family_and_blocked(self):
        now=time.time(); w={'5h':{'remaining':.95,'reset':None},'weekly':{'remaining':.95,'reset':None}}
        routes=routing.Routes([(routing.GEMINI,'gemini-a',w),(routing.GEMINI,'gemini-b',w),(routing.CLAUDE,'claude-a',w),(routing.CLAUDE,'claude-b',w)]); routes.observed_at=now
        p={'model_preferences':{'agy':{'complex':['claude-b','gemini-b','missing']}}}
        blocked={'agy:model:gemini-b':now+10}
        result=m.rank_agy_models(routes,{'complexity':'complex'},p,now,120,blocked)
        self.assertEqual(result['model_order'],['gemini-a','gemini-b','claude-b','claude-a'])
        self.assertIsNone(m.rank_agy_models(routes,{'complexity':'complex'},p,now+200,120,{}))
    def test_cli_list_explain_cache_only(self):
        self.store()
        with patch.dict(os.environ,{'AI_ORCHESTRATOR_HOME':str(self.root)}),patch.object(m,'refresh',side_effect=AssertionError('probe')),contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['models','list','--agent','codex','--path',str(self.cwd),'--json']),0)
            self.assertEqual(json.loads(out.getvalue())['codex']['models'][0]['model'],'gpt-fixture')
        with patch.dict(os.environ,{'AI_ORCHESTRATOR_HOME':str(self.root)}),patch.object(m,'refresh',side_effect=AssertionError('probe')),contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['route','explain','--routing','adaptive','--prompt','Audit security','--json']),0)
            self.assertEqual(json.loads(out.getvalue())['task_profile']['complexity'],'complex')
    def test_rpc_catalog_pagination_no_turns(self):
        script=self.base/'rpc.py'; record=self.base/'methods.jsonl'
        script.write_text('''import json,sys
from pathlib import Path
record=Path(sys.argv[1])
for line in sys.stdin:
 r=json.loads(line); method=r['method']; params=r.get('params',{})
 with record.open('a') as f: f.write(json.dumps(method)+'\\n')
 if 'id' not in r: continue
 if method=='initialize': result={}
 elif method=='model/list':
  result={'data':[{'model':'second' if params.get('cursor') else 'first'}],'nextCursor':None if params.get('cursor') else 'next'}
 elif method=='config/read': result={'config':{'model':'first','secret_fixture':'must-not-return'}}
 else: raise AssertionError(method)
 print(json.dumps({'id':r['id'],'result':result}),flush=True)
''')
        result=usage.codex_limits([sys.executable,str(script),str(record)],timeout=5,catalog=True,cwd=self.cwd)
        self.assertEqual([x['model'] for x in result['data']],['first','second'])
        self.assertEqual(result['configured_model'],'first'); self.assertNotIn('secret_fixture',str(result))
        self.assertEqual([json.loads(x) for x in record.read_text().splitlines()],['initialize','initialized','model/list','model/list','config/read'])
    def test_actual_engine_passes_supported_effort(self):
        # A fake executable named codex exercises the real standard adapter,
        # App Server and launch argv; no network or native user state.
        binary=self.base/'codex'; record=self.base/'argv.json'
        catalog=json.dumps(self.catalog['data'])
        binary.write_text('#!'+sys.executable+'\n'+f'''import sys,json
from pathlib import Path
args=sys.argv[1:]
if '--version' in args: print('codex-cli 0.177.3'); sys.exit(0)
if 'app-server' in args:
 for line in sys.stdin:
  r=json.loads(line)
  if 'id' not in r: continue
  method=r['method']
  if method=='initialize': result={{}}
  elif method=='model/list': result={{'data':json.loads({catalog!r}),'nextCursor':None}}
  elif method=='config/read': result={{'config':{{}}}}
  else: raise AssertionError(method)
  print(json.dumps({{'id':r['id'],'result':result}}),flush=True)
 sys.exit(0)
Path({str(record)!r}).write_text(json.dumps(args))
sys.stdin.read()
print(json.dumps({{'type':'thread.started','thread_id':'12345678-1234-1234-1234-123456789abc'}}))
print(json.dumps({{'type':'item.completed','item':{{'type':'agent_message','text':'ORCHESTRATOR_STATUS: DONE'}}}}))
print(json.dumps({{'type':'turn.completed','usage':{{}}}}))
'''); binary.chmod(0o700)
        subprocess.run(['git','init','-q',str(self.cwd)],check=True)
        subprocess.run(['git','-C',str(self.cwd),'-c','user.name=Test','-c','user.email=test@example.invalid','commit','--allow-empty','-qm','init'],check=True)
        state=State(self.root); self.addCleanup(state.close)
        self.cfg['bridge']['auto_start']=False
        pid=state.write('INSERT INTO projects(name,path) VALUES(?,?)',('fixture',str(self.cwd)))
        tid=state.create(pid,'Audit security and fix migration')
        with patch.dict(os.environ,{'PATH':str(self.base)+os.pathsep+os.environ['PATH']}),patch.object(intelligent,'candidates',return_value=[intelligent.Candidate('codex','observed',90),intelligent.Candidate('agy','observed',90)]):
            self.assertEqual(run_task(state,tid,self.cfg,['codex','agy'],full=True,auto_wait=False,wait_seconds=0),0)
        args=json.loads(record.read_text()); self.assertEqual(args[args.index('--model')+1],'gpt-fixture')
        self.assertIn('model_reasoning_effort="high"',args)
        self.assertEqual(state.one('SELECT model FROM runs WHERE task_id=?',(tid,))[0],'gpt-fixture')
        event=json.loads(state.one("SELECT detail FROM events WHERE kind='routing_capability_decision'")[0]); self.assertEqual(event['reasoning'],'high')
        self.assertNotIn('Audit security and fix migration',str(event))
