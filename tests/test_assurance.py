import json
import subprocess
import unittest
from unittest.mock import patch
import test_pipeline
from orchestrator import adapters,routing,gitstate


class Assurance(unittest.TestCase):
    setUp=test_pipeline.Pipeline.setUp

    def git(self,*args):
        return subprocess.check_output(['git','-c','user.name=test','-c','user.email=test@example.org',*args],cwd=self.repo)

    def test_hidden(self):
        f=self.repo/'source'
        f.write_text('aa')
        self.git('add','source')
        self.git('commit','-qm','init')
        for flag in ('assume-unchanged','skip-worktree'):
            with self.subTest(flag=flag):
                self.git('update-index','--'+flag,'source')
                index=self.git('ls-files','-v')
                first=gitstate.snapshot(self.repo)
                f.write_text('bb')
                second=gitstate.snapshot(self.repo)
                f.unlink()
                missing=gitstate.snapshot(self.repo)
                f.write_text('aa')
                self.assertEqual(index,self.git('ls-files','-v'))
                self.git('update-index','--no-'+flag,'source')
                self.assertNotEqual(first['fingerprint'],second['fingerprint'])
                self.assertNotEqual(second['fingerprint'],missing['fingerprint'])

    def test_diagnostics(self):
        errors=[dict(type='error',message='usage_limit_reached'),{'type':'turn.failed','error':{'message':'Request failed'}}]
        self.assertEqual(adapters.parse('codex',map(json.dumps,errors),'',1).kind,'quota')
        errors[-1]['error']['message']='authentication required'
        self.assertEqual(adapters.parse('codex',map(json.dumps,errors),'',1).kind,'auth')
        self.assertEqual(adapters.parse('codex',map(json.dumps,errors+[dict(type='turn.completed')]),'',0).kind,'success')

    def test_warning(self):
        self.assertEqual(adapters.parse('codex',[],'Warning: usage limit reached\nfatal: permission denied',1).kind,'error')

    def test_native(self):
        events=[dict(type='item.completed',item=dict(type='command_execution',command='git push',exit_code=0)),
                dict(type='turn.failed',error='usage_limit_reached')]
        self.assertTrue(adapters.parse('codex',map(json.dumps,events),'',1).uncertain)

    def test_probe(self):
        rows=[('group','test',{'weekly':dict(remaining=0,reset=1)})]
        with patch.object(routing,'probe_routes',side_effect=[rows,[]]):
            routing.measured_routes(self.db,self.cfg,self.repo)
        self.assertEqual(self.db.one("SELECT count(*) FROM quota_observations WHERE route='agy:group'")[0],1)
        self.assertEqual(self.db.one('SELECT status FROM quota_observations ORDER BY id DESC')[0],'temporarily_unavailable')

    def test_time(self):
        import datetime as dt
        now=dt.datetime(2026,12,14,6,tzinfo=dt.timezone.utc)
        for text,hour,day in [('7:18 AM',7,14),('7:18 PM',19,14),('12:00 AM',0,15),('12:00 PM',12,14),('19:18',19,14)]:
            value,quality=adapters.clock_hint('try again at '+text+' UTC',now)
            actual=dt.datetime.fromtimestamp(value,dt.timezone.utc)
            self.assertEqual((actual.hour,actual.day,quality),(hour,day,'explicit_zone'))
        self.assertEqual(adapters.clock_hint('try again tomorrow at 7:18 AM UTC+02:00',now)[0],dt.datetime(2026,12,15,5,18,tzinfo=dt.timezone.utc).timestamp())
        self.assertEqual(adapters.clock_hint('try again at 25:01',now),(None,'unknown'))
        self.assertEqual(adapters.clock_hint('try again at 7:18 AM',now)[1],'estimated')

    def test_real_message(self):
        # Очищене повідомлення з реального спостереження власника, 14.12.2026.
        msg='You’ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit https://chatgpt.com/settings/usage to purchase more credits or try again at 7:18 AM.'
        result=adapters.parse('codex',[json.dumps(dict(type='turn.failed',error=dict(message=msg)))],'',1)
        self.assertEqual(result.kind,'quota')
        self.assertIsNone(result.reset_at)
        self.assertEqual(result.diagnostic.time_quality,'estimated')
        self.assertIn('7:18 AM',result.error)

    def test_route_display(self):
        from orchestrator.console import route_status
        for agent in ('codex','agy'):
            for status in ('running','success','quota'):
                last=dict(agent=agent,model='model-'+agent,status=status,started=10,finished=None if status=='running' else 20)
                info=route_status('codex',last,dict(created=2,updated=21,result=0 if status=='success' else None),{},30)
                self.assertEqual(info['last_model'],'model-'+info['last_agent'])
                self.assertEqual(info['current_agent'],agent if status=='running' else None)
                self.assertEqual(info['preferred_agent'],'codex')
                self.assertEqual(info['attempt_elapsed'],20 if status=='running' else 10)

    def test_cursor(self):
        from orchestrator import runtime
        tid=self.db.create(1,'test')
        with patch('builtins.print') as display:
            for i in range(2):
                self.db.event(tid,None,'output','message'+str(i))
                runtime.follow(self.db,tid,watch=False,interactive=True)
            self.assertEqual([c.args[0] for c in display.call_args_list],['message0','message1'])

    def test_doctor_missing_registration(self):
        from orchestrator.failover import doctor
        self.cfg['bridge']['auto_start']=True
        info=doctor(self.db,self.cfg,self.repo)
        self.assertEqual(info['agy']['mcp'],'blocked')
        self.assertFalse((self.root/'mcp-v4.json').exists())

    def test_repeated_probe(self):
        with patch.object(routing,'probe_routes',side_effect=[[('group','test',{'weekly':dict(remaining=0,reset=1)})],[]]):
            routing.measured_routes(self.db,self.cfg,self.repo)
        row=self.db.one('SELECT * FROM quota_probes ORDER BY id DESC')
        self.assertIsNone(row['observed_at'])
        self.assertEqual(row['probe_status'],'failed')
        self.assertIsNotNone(row['last_successful_observation'])

    def test_after_restart(self):
        from orchestrator import runtime,scheduler,engine
        from orchestrator.state import State
        from contextlib import closing
        import time
        self.cfg['agents']['codex']['env']['MOCK_CODEX']='quota'
        self.cfg['history']={'codex_home':str(self.root/'broken')}
        folder=self.root/'broken/sessions'
        folder.mkdir(parents=True)
        (folder/'rollout-broken.jsonl').write_bytes(b'{invalid')
        tid=self.db.create(1,'first')
        scheduler.schedule(self.db.db,tid,self.cfg,900)
        self.db.db.commit()
        self.db.task_status(tid,'queued')
        self.db.task_status(tid,'running')
        self.db.block('agy',time.time()+200,'quota')
        self.assertEqual(engine.run_task(self.db,tid,self.cfg,['codex','agy']),scheduler.DEFERRED)
        with closing(State(self.root)) as other:
            other.write("DELETE FROM quota_state WHERE agent='agy'")
            other.task_status(tid,'running')
            self.assertEqual(engine.run_task(other,tid,self.cfg,['codex','agy']),0)
            self.assertEqual(other.one('SELECT status FROM failover_history')[0],'destination_completed')
            second=other.create(1,'next',tid)
            self.assertEqual(engine.run_task(other,second,self.cfg,['codex','agy']),0)
            self.assertEqual(other.one("SELECT count(DISTINCT native_id) FROM runs WHERE agent='agy'")[0],1)
            self.assertEqual(other.one('SELECT agent FROM runs WHERE task_id=?',(second,))[0],'agy')
            other.write("UPDATE quota_state SET blocked_until=0")
            self.cfg['agents']['codex']['env']['MOCK_CODEX']='done'
            third=other.create(1,'again',second)
            self.assertEqual(engine.run_task(other,third,self.cfg,['codex','agy']),0)
            self.assertEqual(other.one('SELECT agent FROM runs WHERE task_id=?',(third,))[0],'codex')

    def test_structured_priority(self):
        for error,kind in [({'status':429},'rate_limit'),({'code':'invalid_api_key','message':'usage limit'},'auth'),
                           ({'code':'rate_limit_exceeded','message':'usage limit'},'rate_limit')]:
            self.assertEqual(adapters.parse('codex',[json.dumps(dict(type='turn.failed',error=error))],'',1).kind,kind)
        self.assertEqual(adapters.parse('codex',[json.dumps(dict(type='error',message='usage_limit_reached')),
            json.dumps(dict(type='turn.started')),json.dumps(dict(type='turn.failed',error='failure'))],'',1).kind,'error')

    def test_dst(self):
        import datetime as dt
        import time,os
        try:
            with patch.dict(os.environ,TZ='Europe/Berlin'):
                time.tzset()
                for month,day in [(3,29),(10,25)]:
                    self.assertEqual(adapters.clock_hint('try again at 02:30',
                        dt.datetime(2026,month,day,0,tzinfo=dt.timezone.utc)),(None,'ambiguous'))
        finally: time.tzset()

    def test_receipt_changed(self):
        from scripts.release_readiness import verified_record,file_digest,__version__
        p=self.root/'proof'
        p.write_text('checked')
        item=dict(criterion='integration',type='integration_mock',date='now',status='passed',
            path=str(p),sha256=file_digest(p),version=__version__,fingerprint='x',component_fingerprint='x')
        self.assertEqual(verified_record(item,'integration','x'),'passed')
        p.write_text('stale')
        self.assertEqual(verified_record(item,'integration','x'),'pending')

    def test_mcp_required(self):
        from orchestrator import engine
        self.cfg.update(require_mcp=True)
        self.cfg['bridge']['auto_start']=True
        self.cfg['agents']['codex']['env']['MOCK_CODEX']='quota'
        self.cfg['history']={'codex_home':str(self.root/'empty')}
        tid=self.db.create(1,'test')
        self.assertEqual(engine.run_task(self.db,tid,self.cfg,['codex','agy']),2)
        row=self.db.one('SELECT * FROM failover_history')
        self.assertEqual(row['status'],'blocked_by_safety')
        self.assertIsNone(row['destination_started_at'])

    def test_manual_record_not_natural(self):
        from scripts.release_readiness import quota_events
        self.assertEqual(quota_events(self.root),[])
