import json
import os
import time
import unittest
from unittest.mock import patch
import test_pipeline
from test_assurance import Assurance as _Base
from orchestrator import adapters,engine,failover,gitstate,mcp,routing,scheduler
from scripts import release_readiness as rr


class Integrity(unittest.TestCase):
    setUp=test_pipeline.Pipeline.setUp
    git=_Base.git

    def test_deferred_origin(self):
        self.cfg['agents']['codex']['env']['MOCK_CODEX']='quota'
        self.cfg['history']={'codex_home':str(self.root/'empty')}
        tid=self.db.create(1,'offline')
        scheduler.schedule(self.db.db,tid,self.cfg,99999)
        self.db.db.commit()
        self.db.task_status(tid,'running')
        self.assertEqual(engine.run_task(self.db,tid,self.cfg,['codex']),scheduler.DEFERRED)
        self.assertTrue(self.db.one('SELECT native_id FROM runs')[0])
        self.assertEqual(self.db.one('SELECT mode FROM failover_history')[0],'synthetic_test')

    def test_forged(self):
        for checks in ({'automatic':False},{},{'automatic':True},None):
            p=self.root/'proof'
            p.write_text(json.dumps([dict(mode='automatic_quota',review='owner_review',source_version=rr.__version__,checks=checks)]))
            item=dict(criterion='natural_quota',status='passed',date='now',type='real_provider',
                      fingerprint='a',component_fingerprint='a',version=rr.__version__,path=str(p),sha256=rr.file_digest(p))
            self.assertEqual(rr.verified_record(item,'natural_quota','a'),'pending')

    def test_hidden_complete(self):
        f=self.repo/'x'
        f.write_text('one')
        self.git('add','x')
        for flag in ('assume-unchanged','skip-worktree'):
            self.git('update-index','--'+flag,'x')
            a=gitstate.snapshot(self.repo)
            f.write_text('two')
            b=gitstate.snapshot(self.repo)
            self.assertFalse(a['incomplete'] or b['incomplete'])
            self.assertNotEqual(a['fingerprint'],b['fingerprint'])
            f.unlink()
            self.assertEqual(gitstate.snapshot(self.repo)['incomplete'],flag!='skip-worktree')
            f.write_text('one')
            self.git('update-index','--no-'+flag,'x')

    def test_nested(self):
        for k,v,expected in [('code','rate_limit_exceeded','rate_limit'),('type','invalid_api_key','auth'),('status_code',429,'rate_limit')]:
            error={k:v,'message':'usage limit'}
            for provider,entry in [('codex',dict(type='error',error=error)),
                    ('agy',dict(event='result',result=dict(status='ERROR',error=dict(error=error))))]:
                with self.subTest(provider=provider,code=v):
                    self.assertEqual(adapters.parse(provider,[json.dumps(entry)],'',1).kind,expected)

    def test_windows(self):
        windows={'weekly':dict(remaining=.1,reset=200),'5h':dict(remaining=.9,reset=10)}
        self.assertNotEqual(routing.assess(windows,95,100,30).availability,'available')
        windows['5h']=dict(remaining=None,reset=None)
        self.assertEqual(routing.assess(windows,95,100,30).availability,'unknown')

    def test_failed_refresh(self):
        rows=[('group','test',{'weekly':dict(remaining=0,reset=1)})]
        with patch.object(routing,'probe_routes',side_effect=[rows,[]]):
            result=routing.measured_routes(self.db,self.cfg,self.repo)
        self.assertEqual(result.observed_at,self.db.one("SELECT observed FROM quota_observations WHERE window='weekly'")[0])

    def test_binding(self):
        with self.assertRaises(RuntimeError):
            mcp.link(self.root,self.cfg,self.repo,self.root)

del _Base

class Boundaries(unittest.TestCase):
    setUp=test_pipeline.Pipeline.setUp

    def test_link_lease_and_restore(self):
        from orchestrator.state import lock
        cfg=engine.load_config(self.repo)
        owner=self.root/'owner'
        owner.mkdir(mode=0o700)
        key='a'*36
        config=self.root/'thirdparty'
        mcp.atomic_json(config,{'mcpServers':{mcp.NAME:mcp.agy_entry(key),'keep':{}}})
        original=config.read_bytes()
        mcp.atomic_json(owner/'mcp-v4.json',dict(configured=True,token=key))
        with patch.object(mcp,'agy_config',return_value=config),patch.object(mcp,'codex_entry',return_value=True),patch.object(mcp,'lease_dir',return_value=self.root/'lease'):
            with lock(owner),self.assertRaises(RuntimeError):
                mcp.link(self.root,cfg,self.repo,owner)
            with patch.object(mcp,'port_busy',return_value=True),self.assertRaises(RuntimeError):
                mcp.link(self.root,cfg,self.repo,owner)
            mcp.link(self.root,cfg,self.repo,owner)
            self.assertEqual(mcp.settings(self.root)['token'],key)
            self.assertNotIn(key,(self.root/'mcp-owner.json').read_text())
            self.assertFalse((self.root/'mcp-v4.json').exists())
            self.assertFalse(mcp.busy())
            (owner/'mcp-v4.json').chmod(0o644)
            with self.assertRaises(RuntimeError): mcp.settings(self.root)
            mcp.link(self.root,cfg,self.repo,None)
            self.assertEqual(mcp.settings(self.root),{})
            self.assertEqual(config.read_bytes(),original)

    def test_unpinned(self):
        from orchestrator import provenance
        import sys
        for spec in [dict(command=[sys.executable]),dict(command=['codex'],expected_version='0.177.3')]:
            with patch('shutil.which',return_value=sys.executable),patch.object(provenance,'identify',return_value=('a'*64,'0.177.3')):
                row=provenance.observe('codex',spec,self.repo,failover.standard(spec,'codex'))
                self.assertEqual(row['origin'],'unknown')

    def test_races(self):
        x=self.repo/'x'
        x.write_text('x')
        original=gitstate.git_digest
        def changing(*args):
            if 'diff' in args: x.write_text('b')
            return original(*args)
        with patch.object(gitstate,'git_digest',side_effect=changing):
            self.assertTrue(gitstate.snapshot(self.repo)['incomplete'])
        with patch.object(gitstate,'hidden',side_effect=[[],[b'h  x']]):
            self.assertTrue(gitstate.snapshot(self.repo)['incomplete'])

    def test_mixed(self):
        from orchestrator import provenance
        self.cfg['agents']['codex']['env']['MOCK_CODEX']='quota'
        self.cfg['history']={'codex_home':str(self.root/'empty')}
        tid=self.db.create(1,'test')
        with patch.object(provenance,'observe',side_effect=[{'origin':'integration_mock'},{'origin':'local_cli'}]):
            self.assertEqual(engine.run_task(self.db,tid,self.cfg,['codex','agy']),0)
        self.assertEqual(self.db.one('SELECT mode FROM failover_history')[0],'synthetic_test')
        self.assertNotEqual(rr.quota_events(self.root)[0]['review'],'owner_review')

    def test_dest_mock(self):
        from orchestrator import provenance
        with self.db.db:
            tid=self.db.create(1,'offline')
            self.db.db.execute("INSERT INTO runs(task_id,agent,status,started) VALUES(1,'codex','quota',1)")
            self.db.db.execute("INSERT INTO runs(task_id,agent,status,started) VALUES(1,'agy','running',2)")
            self.db.db.execute("INSERT INTO failover_transitions(task,source,mode,status) VALUES(1,1,'automatic_quota','checkpoint_saved')")
            failover.select(self.db.db,failover.pending(self.db,tid),2,{},'test','hash',{'origin':'integration_mock'})
        self.assertEqual(self.db.one('SELECT mode FROM failover_history')[0],'synthetic_test')

    def test_reboot_guard(self):
        from scripts import reboot
        with patch.object(reboot,'ROOT',self.root),patch.object(reboot,'boot',return_value='new'):
            with self.assertRaisesRegex(RuntimeError,'збірк'):
                reboot.verify(dict(boot='old',job=['a',123,'prev'],project=1,build='wrong'))

    def test_short_trace_is_not_endurance(self):
        from orchestrator.provenance import BUILD
        path=self.root/'trace'
        events=[dict(event='start'),dict(event='sample',uncertain=0),dict(event='sample',uncertain=0),
                dict(event='summary',summary={'done':1},unexpected=0,uncertain=0,switches=1,deferrals=1),
                dict(event='passed',requested=20)]
        path.write_text(''.join(json.dumps(dict(row,pid=1,identity='a',elapsed=i*5,build=BUILD))+'\n'
                                for i,row in enumerate(events)))
        self.assertFalse(rr.sustained(path))
