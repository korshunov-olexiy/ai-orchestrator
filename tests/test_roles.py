import unittest,json
import test_pipeline
from orchestrator import adapters,workflow

class Roles(unittest.TestCase):
    setUp=test_pipeline.Pipeline.setUp
    trust=test_pipeline.Pipeline.trust
    pipeline=test_pipeline.Pipeline.pipeline

    def test_required(self):
        self.cfg.update(workflow_routes={'implement':['agy'],'review':['agy']},independent_review_required=True)
        (self.root/'config.json').write_text(json.dumps(self.cfg))
        w=self.pipeline()
        self.assertEqual(w['state'],'partial')
        self.assertIn('unavailable',w['report'])

    def test_policy(self):
        self.assertFalse(adapters.restricted('agy',{'command':['wrapper']}))
        self.assertEqual(workflow.independence({'codex','agy'},'agy'),'partially independent')

    def test_handoff(self):
        from orchestrator import runtime
        from unittest.mock import patch
        import os
        tid=self.db.create(1,'staged task')
        with patch.dict(os.environ,MOCK_CODEX='review'):
            self.assertEqual(runtime.submit(self.db,tid,self.cfg,['codex'],True,False,0),2)
        with self.assertRaises(ValueError): runtime.handoff(self.db,2,tid,self.cfg,'agy')
        self.assertEqual(runtime.handoff(self.db,1,tid,self.cfg,'agy'),0)
        self.assertEqual(self.db.task(tid)['status'],'done')
        self.assertEqual(self.db.one('SELECT mode FROM failover_transitions')[0],'manual_handoff')
        with self.assertRaises(ValueError): runtime.handoff(self.db,1,tid,self.cfg,'codex')

    def test_protected_log(self):
        from orchestrator.engine import rotate
        tid=self.db.create(1,'test')
        self.db.task_status(tid,'cancelled')
        folder=self.db.data/'logs'/'run-00000001'
        folder.mkdir(parents=True)
        path=folder/'stderr.log'
        path.write_text('error')
        self.db.write("INSERT INTO runs(task_id,agent,status,started,finished,log_dir) VALUES(1,'codex','error',1,2,?)",(str(folder),))
        self.db.write("INSERT INTO evidence(run_id,resolution) VALUES(1,'unresolved')")
        rotate(self.db,0)
        self.assertTrue(path.exists())

    def test_stale_receipt(self):
        from scripts.release_readiness import evaluate
        item=dict(version='rc',fingerprint='abc',date='2026-12-14',status='passed')
        self.assertEqual(evaluate(item,'rc','abc'),'passed')
        self.assertEqual(evaluate(item,'rc','def'),'pending')
        self.assertEqual(evaluate(item,'rc2','abc'),'pending')

    def test_partial_log(self):
        from orchestrator.joblog import page
        p=self.root/'short'
        p.write_bytes(b'abc\xf0\x9f')
        with self.assertRaises(ValueError): page(p,0)
        import os
        if hasattr(os,'link'):
            os.link(p,self.root/'link')
            with self.assertRaises(ValueError): page(p,0,2)
        else:
            from unittest.mock import patch,Mock
            with patch('orchestrator.joblog.os.fstat',return_value=Mock(st_mode=p.stat().st_mode,st_nlink=2)):
                with self.assertRaises(ValueError): page(p,0,2)

    def test_boot_guard(self):
        from scripts import reboot
        from unittest.mock import patch
        with patch.object(reboot,'boot',return_value='same'):
            with self.assertRaisesRegex(RuntimeError,'pending'):
                reboot.verify(dict(boot='same'))

    def test_rejected_client_leaves_no_evidence_in_next_run(self):
        from orchestrator.tools import Ledger
        from orchestrator.mcp_server import Tools
        tid=self.db.create(1,'current')
        bridge=Tools(self.repo,ledger=Ledger(self.root,1,tid,None),binding='current')
        self.addCleanup(bridge.close)
        self.assertTrue(bridge.call('termux_command',{'run_id':'old','command':'pwd'})['isError'])
        bridge.revoked=True
        self.assertTrue(bridge.call('project_info',{'run_id':'current'})['isError'])
        self.assertFalse(bridge.operations)
        self.assertEqual(self.db.one('SELECT count(*) FROM tool_calls')[0],0)

    def test_role_route_restrictions(self):
        cfg=self.cfg|dict(workflow_routes={'implement':['agy','codex'],'review':['codex']},
                          independent_review_required=True)
        self.assertEqual(workflow.routes(cfg,'implement',set()),['agy','codex'])
        self.assertEqual(workflow.routes(cfg,'review',{'agy','codex'}),[])
        self.assertEqual(workflow.routes(cfg,'review',{'agy'}),['codex'])

    def test_private_storage_guard(self):
        from orchestrator.state import check_capacity
        with self.assertRaises(RuntimeError):
            check_capacity(self.db,dict(storage_budget=1))
        self.assertEqual(self.db.one('PRAGMA integrity_check')[0],'ok')

    def test_inspection_checkpoint(self):
        from orchestrator.gitstate import snapshot
        from orchestrator.mcp_server import Tools
        from orchestrator.tools import Ledger
        for name in ('code.py','.env','hidden.py'):
            (self.repo/name).write_text('example')
        tid=self.db.create(1,'review')
        run=self.db.write("INSERT INTO runs(task_id,agent,status,started) VALUES(1,'codex','running',0)")
        self.db.checkpoint(tid,run,'before',snapshot(self.repo))
        ledger=Ledger(self.root,1,tid,run,config={'exclude':['hidden.py']})
        bridge=Tools(self.repo,ledger=ledger,profile='review')
        self.addCleanup(bridge.close)
        res=bridge.call('git_status',{})
        self.assertFalse(res['isError'])
        data=json.loads(res['content'][0]['text'])
        self.assertEqual(data['changes'],[{'path':'code.py','status':'??'}])
        self.assertTrue(bridge.call('git_diff',{})['isError'])

    def test_review_respects_all_authors(self):
        from orchestrator import runtime
        from unittest.mock import patch
        tid=self.db.create(1,'first')
        self.db.task_status(tid,'running')
        self.db.task_status(tid,'done')
        for agent in ('codex','agy'):
            self.db.write("INSERT INTO runs(task_id,agent,status,started) VALUES(1,?,'success',1)",(agent,))
        self.cfg['independent_review_required']=True
        with patch.object(runtime,'submit'), self.assertRaises(ValueError):
            runtime.review(self.db,tid,self.cfg)

    def test_workflow_policy(self):
        from orchestrator import runtime
        from unittest.mock import patch
        self.trust()
        self.cfg['independent_review_required']=True
        (self.root/'config.json').write_text(json.dumps(self.cfg))
        wid=workflow.create(self.db,1,'pipeline','goal')
        self.cfg['independent_review_required']=False
        with patch.object(runtime,'start'):
            workflow.pump(self.db,1,self.cfg)
        self.assertTrue(workflow.policy_for(self.db,wid,self.cfg)['independent_review_required'])

    def test_mcp_version(self):
        from unittest.mock import patch
        from orchestrator import mcp,__version__
        with patch.object(mcp,'rpc',side_effect=RuntimeError) as rpc:
            with self.assertRaises(RuntimeError): mcp.verify('fixture',self.repo)
        self.assertEqual(rpc.call_args.args[2]['clientInfo']['version'],__version__)
