"""1.2 adaptive routing and quota presentation; all provider data are fixtures."""
from dataclasses import asdict
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from orchestrator import intelligent, routing, usage
from orchestrator.engine import load_config
from orchestrator.quota import parse_usage, parse_usage_table, timestamp
from orchestrator.state import State
from orchestrator.cli import main

TABLE = '''Quota:
Gemini Models          Weekly Limit Remaining     0%        2026-12-20 14:44 EET
Gemini Models          Five Hour Limit Remaining  disabled
Claude and GPT models  Weekly Limit Remaining     95%       2026-12-20 12:28 EET
Claude and GPT models  Five Hour Limit Remaining  100%      1970-01-01 03:00 MSK
'''

class IntelligentRoutingTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.state=State(self.root); self.addCleanup(self.state.close)
        self.cfg=load_config(self.root)
        self.cfg['routing_policy']['mode']='adaptive'
        self.now=time.time()
        self.pid=self.state.write('INSERT INTO projects(name,path) VALUES(?,?)',('fixture',str(self.root)))
        self.tid=self.state.create(self.pid,'Implement search')

    def cache(self, provider, groups, *, age=0, quality='reported', attempt='ok'):
        obs=self.now-age
        rows=[]
        for family, pair in groups.items():
            for window,v in zip(('5h','weekly'), pair):
                rows.append(asdict(usage.UsageSnapshot(provider,family,window,v,None,obs,obs+120,'fixture',quality if v is not None else 'disabled')))
        m=usage.Monitor(self.root,self.cfg); self.addCleanup(m.close)
        scope,label=usage.account_scope(provider,self.cfg)
        usage.atomic_json(m.root/(provider+'.json'),dict(cache_version=usage.CACHE_VERSION,account_scope=scope,scope_label=label,rows=rows,last_attempt_status=attempt,last_attempt_at=obs,last_success_at=obs,errors=0,status='ok'))

    def setup_quotas(self, codex=5, agy=95, **kw):
        self.cache('codex',{'Codex':(codex,50)})
        self.cache('agy',{routing.GEMINI:(None,0),routing.CLAUDE:(100,agy)},**kw)

    def test_low_preferred_changes_only_initial_order(self):
        self.setup_quotas()
        original=['codex','agy']
        with patch('orchestrator.usage.probe',side_effect=AssertionError('network')):
            chosen=intelligent.first_launch_order(self.state,self.state.task(self.tid),self.cfg,original,True,False,0)
        self.assertEqual(chosen,['agy','codex']); self.assertEqual(original,['codex','agy'])
        data=json.loads(self.state.one("SELECT detail FROM events WHERE kind='routing_decision'")[0])
        self.assertEqual(data['reason'],'quota_headroom_preference')
        self.assertEqual(self.state.all('SELECT * FROM quota_state'),[])
        self.assertEqual(self.state.all('SELECT * FROM runs'),[])

    def test_fixed_and_healthy_priority_preserved(self):
        self.setup_quotas(codex=45)
        self.assertEqual(intelligent.explain(self.state,self.cfg,['codex','agy'])['effective_order'],['codex','agy'])
        self.setup_quotas()
        self.cfg['routing_policy']['mode']='fixed'
        self.assertEqual(intelligent.explain(self.state,self.cfg,['codex','agy'])['effective_order'],['codex','agy'])

    def test_failed_stale_rounded_and_scope_changed_not_routing_evidence(self):
        for kw in ({'age':200},{'quality':'rounded'},{'attempt':'failed'}):
            with self.subTest(kw=kw):
                self.setup_quotas(**kw)
                self.assertEqual(intelligent.explain(self.state,self.cfg,['codex','agy'])['effective_order'],['codex','agy'])
        self.setup_quotas()
        with patch.dict(os.environ,{'AGY_HOME':str(self.root/'changed')}):
            self.assertEqual(intelligent.explain(self.state,self.cfg,['codex','agy'])['effective_order'],['codex','agy'])

    def test_manual_cooldown_and_no_alternative(self):
        self.setup_quotas()
        self.state.block('agy',self.now+100,'manual')
        data=intelligent.explain(self.state,self.cfg,['codex','agy'])
        self.assertEqual(data['next_candidate'],'codex'); self.assertEqual(data['candidates'][1]['status'],'local_cooldown')
        self.state.block('codex',self.now+100,'manual')
        self.assertIsNone(intelligent.explain(self.state,self.cfg,['codex','agy'])['next_candidate'])

    def test_existing_conversation_safe_sensitive_pinned_and_single_agent(self):
        self.setup_quotas()
        task=self.state.task(self.tid); order=['codex','agy']
        for full,fresh,attempts in [(False,False,0),(True,True,0),(True,False,1)]:
            self.assertEqual(intelligent.first_launch_order(self.state,task,self.cfg,order,full,fresh,attempts),order)
        self.assertEqual(intelligent.first_launch_order(self.state,task,self.cfg|{'selected_model':'claude-test'},order,True,False,0),order)
        self.assertEqual(intelligent.first_launch_order(self.state,task,self.cfg,['codex'],True,False,0),['codex'])
        with patch('orchestrator.memory.sensitive',return_value=True):
            self.assertEqual(intelligent.first_launch_order(self.state,task,self.cfg,order,True,False,0),order)
        self.state.session(self.tid,'codex','12345678-1234-1234-1234-123456789abc')
        self.assertEqual(intelligent.first_launch_order(self.state,task,self.cfg,order,True,False,0),order)
        self.assertFalse(self.state.one("SELECT 1 FROM events WHERE kind='routing_decision'"))

    def test_rank_live_agy_preserves_model_order_and_blocked_model(self):
        def windows(frac): return {'5h':{'remaining':None,'reset':None,'disabled':True},'weekly':{'remaining':frac,'reset':None}}
        rows=routing.Routes([(routing.GEMINI,'gemini-a',windows(.05)),(routing.CLAUDE,'claude-a',windows(.95)),(routing.CLAUDE,'claude-b',windows(.95))]); rows.observed_at=self.now
        result=intelligent.rank_agy_routes(rows,self.now,120,{},self.cfg['routing_policy'])
        self.assertEqual(result['effective_order'][0],routing.CLAUDE)
        self.assertEqual([x[1] for x in rows],['claude-a','claude-b','gemini-a'])
        rows.sort(key=lambda x:x[0]!=routing.GEMINI)
        self.assertIsNone(intelligent.rank_agy_routes(rows,self.now,120,{'agy:model:claude-a':self.now+1,'agy:model:claude-b':self.now+1},self.cfg['routing_policy']))

    def test_config_validation(self):
        for bad in ({'mode':'random'},{'reserve_percent':True},{'switch_margin_percent':101},{'mystery':3}):
            with self.assertRaises(ValueError): intelligent.validate_policy(bad)
        self.assertEqual(intelligent.validate_policy({})['mode'],'fixed')

    def test_route_explain_and_quota_list_do_not_probe(self):
        self.setup_quotas()
        with patch.dict(os.environ,{'AI_ORCHESTRATOR_HOME':str(self.root)}), patch.object(usage,'probe',side_effect=AssertionError('unexpected probe')), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['route','explain','--routing','adaptive','--json']),0)
            decision=json.loads(out.getvalue())
            self.assertEqual(decision['effective_order'],['agy','codex'])
        with patch.dict(os.environ,{'AI_ORCHESTRATOR_HOME':str(self.root)}), patch.object(usage,'probe',side_effect=AssertionError('unexpected probe')), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(['quota','list']),0)
            self.assertIn('95%',out.getvalue())
            self.assertIn('Доступні квоти',out.getvalue())
            self.assertNotIn('profile:',out.getvalue())
        self.assertFalse(self.state.one("SELECT 1 FROM events WHERE kind='routing_decision'"))

    def test_unavailable_cache_preserves_order(self):
        with patch.object(usage,'Monitor',side_effect=OSError('cache unavailable')):
            decision=intelligent.explain(self.state,self.cfg,['codex','agy'])
        self.assertEqual(decision['effective_order'],['codex','agy'])
        self.assertEqual(decision['candidates'][0]['status'],'cache_unavailable')

    def test_quota_refresh_cli_does_not_set_cooldown(self):
        # Use a fake provider response but the real CLI, cache and SQLite.
        cfg=load_config(self.root)
        snap=usage.UsageSnapshot('agy',routing.CLAUDE,'weekly',95,None,self.now,self.now+120,'fixture')
        with patch.dict(os.environ,{'AI_ORCHESTRATOR_HOME':str(self.root)}), patch.object(usage,'probe',return_value=[snap]) as probe, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['quota','refresh','--agent','agy']),0)
            self.assertEqual(probe.call_count,1)
            self.assertIn('95%',output.getvalue())
            self.assertNotIn('Codex 5h',output.getvalue())
        self.assertEqual(self.state.all('SELECT * FROM quota_state'),[])

class Quota120Tests(unittest.TestCase):
    def test_disabled_weekly_and_epoch(self):
        groups=dict(parse_usage(parse_usage_table(TABLE)))
        self.assertTrue(groups[routing.GEMINI]['5h']['disabled'])
        self.assertEqual(groups[routing.GEMINI]['weekly']['remaining'],0)
        self.assertEqual(groups[routing.CLAUDE]['weekly']['remaining'],.95)
        self.assertIsNone(groups[routing.CLAUDE]['5h']['reset'])
        self.assertIsNone(timestamp(0)); self.assertIsNone(timestamp('1970-01-01T03:00:00+03:00'))
        now=time.time()
        self.assertEqual(routing.assess({'5h':{'remaining':None,'reset':None,'disabled':True},'weekly':{'remaining':.95,'reset':None}},now,now,120).availability,'available')
        self.assertEqual(routing.assess({'5h':{'remaining':None,'reset':None},'weekly':{'remaining':.95,'reset':None}},now,now,120).availability,'unknown')

    def test_table_invalid_rejected(self):
        for raw in (TABLE.replace('95%','105%'), TABLE.replace('EET','UNKNOWN'),TABLE+TABLE.splitlines()[1]+'\n',TABLE.replace('Five Hour Limit Remaining  disabled','unexpected')):
            with self.assertRaises(ValueError): parse_usage_table(raw)

    def test_table_fallback_does_not_become_routing_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cfg=load_config(root)
            # CLI advertises usage but rejects --json; a newer CLI has no
            # known zero-turn legacy protocol. Table remains display-only.
            answers=[(0,'  usage Show quota',''),(2,'','unknown flag --json'),(0,TABLE,''),(0,'99.0.0','')]
            with patch.object(usage,'_run_readonly_cli',side_effect=answers) as call:
                result=usage.shared_agy_usage(root,cfg=cfg)
                self.assertEqual(call.call_count,4)
            self.assertEqual(result.source,'agy usage table (rounded)')
            with patch.object(usage,'shared_agy_usage',return_value=result):
                self.assertTrue(any(x.quality=='rounded' for x in usage.probe('agy',120,cfg,root)))
                with patch.object(routing,'models_for',return_value=['gemini-a','claude-a']):
                    self.assertFalse(routing.probe_routes(cfg,root,root))

    def test_structured_legacy_preferred_over_table_for_known_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cfg=load_config(root)
            structured={'status':'SUCCESS','num_turns':0,'command':{'name':'usage','data':parse_usage_table(TABLE)}}
            answers=[(0,'  usage Show quota',''),(0,TABLE,''),(0,'1.5.25',''),(0,json.dumps(structured),'')]
            with patch.object(usage,'_run_readonly_cli',side_effect=answers):
                result=usage.shared_agy_usage(root,cfg=cfg)
            self.assertEqual(result.source,'agy -p /usage')
            self.assertTrue(parse_usage(result.raw_data))

class EngineRoutingIntegration(unittest.TestCase):
    def test_adaptive_launch_and_real_mock_failover(self):
        import subprocess, sys
        from orchestrator.engine import run_task
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp); root=base/'runtime'; repo=base/'repo'; repo.mkdir()
            subprocess.run(['git','init','-q',str(repo)],check=True,timeout=10)
            subprocess.run(['git','-C',str(repo),'-c','user.name=Test','-c','user.email=test@example.invalid','commit','--allow-empty','-qm','initial'],check=True,timeout=10)
            state=State(root)
            try:
                cfg=load_config(root)
                cfg['routing_policy']['mode']='adaptive'; cfg['bridge']['auto_start']=False
                for a in ('codex','agy'):
                    cfg['agents'][a]['command']=[sys.executable,str(Path(__file__).with_name('mock_agent.py').resolve()),a]
                pid=state.write('INSERT INTO projects(name,path) VALUES(?,?)',('fixture',str(repo)))
                tid=state.create(pid,'Implement search')
                groups={'groups':[{'name':family,'buckets':[{'window':'5h','disabled':True},{'window':'weekly','remaining_fraction':remaining}]} for family,remaining in [(routing.GEMINI,.05),(routing.CLAUDE,.95)]]}
                candidates=[intelligent.Candidate('codex','observed',5,'Codex'),intelligent.Candidate('agy','observed',95,routing.CLAUDE)]
                with patch.object(intelligent,'candidates',return_value=candidates), patch.dict(os.environ,{'MOCK_ROUTES':json.dumps(groups),'MOCK_AGY':'quota','MOCK_CODEX':'done'}):
                    rc=run_task(state,tid,cfg,['codex','agy'],full=True,auto_wait=False,wait_seconds=0)
                self.assertEqual(rc,0)
                runs=[tuple(r) for r in state.all('SELECT agent,model,status FROM runs ORDER BY id')]
                self.assertEqual(runs[0],('agy','claude-sonnet-5-5','quota'))
                self.assertEqual(runs[-1],('codex','','success'))
                self.assertEqual(state.task(tid)['status'],'done')
                self.assertEqual(state.one('PRAGMA integrity_check')[0],'ok')
                self.assertEqual(state.all('PRAGMA foreign_key_check'),[])
            finally: state.close()
