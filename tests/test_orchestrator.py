from contextlib import closing
import json, os, sqlite3, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from orchestrator.adapters import build,parse
from orchestrator.engine import context_prompt, load_config, recover_stale
from orchestrator.state import State,lock

SOURCE=Path(__file__).resolve().parents[1]
MOCK=SOURCE/'tests/mock_agent.py'
SID='12345678-1234-1234-1234-123456789abc'

def lines(*x): return [json.dumps(y) for y in x]

class ParserTests(unittest.TestCase):
    def test_codex_success(self):
        o=parse('codex',lines({'type':'thread.started','thread_id':SID},{'type':'item.completed','item':{'type':'agent_message','text':'quota exhausted discussed\nORCHESTRATOR_STATUS: DONE'}},{'type':'turn.completed'}),'',0)
        self.assertEqual((o.kind,o.completed,o.session),('success',True,SID))
    def test_codex_failure(self):
        o=parse('codex',lines({'type':'turn.failed','error':{'message':'usage_limit_reached'}}),'',1)
        self.assertEqual(o.kind,'quota')
    def test_gy_quota_zero_exit(self):
        self.assertEqual(parse('agy',lines({'event':'result','result':{'status':'ERROR','error':'Individual quota reached'}}),'',0).kind,'quota')
    def test_auth_not_quota(self): self.assertEqual(parse('agy',[],'authentication required; usage limit',1).kind,'auth')
    def test_rate(self): self.assertEqual(parse('agy',[],'HTTP 429',1).kind,'rate_limit')
    def test_reset(self): self.assertIsNotNone(parse('codex',[],'usage_limit_reached; reset_at: 2026-12-20T04:00:00+02:00',1).reset_at)
    def test_tool_error_not_quota(self): self.assertEqual(parse('codex',lines({'type':'item.completed','item':{'type':'command_execution','aggregated_output':'quota exceeded'}}),'',1).kind,'error')
    def test_missing_terminal(self): self.assertEqual(parse('codex',[],'',0).kind,'error')
    def test_interrupt_priority(self): self.assertEqual(parse('codex',[],'quota exceeded',1,True).kind,'interrupted')
    def test_argv(self):
        a,p=build('codex',{'command':['codex']},'hi',SID); self.assertEqual(a[-3:],['resume',SID,'-']); self.assertEqual(p,'hi'); self.assertIn('read-only',a)
        a,p=build('agy',{'command':['agy']},'hi',SID,True); self.assertIn('--dangerously-skip-permissions',a); self.assertIn('--conversation',a); self.assertEqual(a[-1],'hi')

class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); base=Path(self.temp.name); self.home=base/'runtime'; self.home.mkdir(); self.repo=base/'git repo'; self.repo.mkdir(); self.bin=base/'bin'; self.env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(self.home),PYTHONPATH=str(SOURCE),PYTHONDONTWRITEBYTECODE='1')
        subprocess.run(['git','init','-q',str(self.repo)],check=True)
        subprocess.run(['git','-C',str(self.repo),'-c','user.name=Test','-c','user.email=test@example.invalid','commit','--allow-empty','-qm','initial'],check=True)
        self.cfg=json.loads((SOURCE/'config.example.json').read_text())
        for a in ['codex','agy']: self.cfg['agents'][a]['command']=[sys.executable,str(MOCK),a]
        self.save(); self.call('project','add','demo',str(self.repo))
    def tearDown(self): self.temp.cleanup()
    def save(self): (self.home/'config.json').write_text(json.dumps(self.cfg))
    def call(self,*args,expected=0,env=None):
        p=subprocess.run([sys.executable,'-m','orchestrator',*args],env=self.env| (env or {}),cwd=SOURCE,capture_output=True,text=True,timeout=20)
        self.assertEqual(p.returncode,expected,p.stdout+p.stderr); return p.stdout
    def db(self,sql):
        with closing(sqlite3.connect(self.home/'state-v6/runtime.db')) as c, c: return c.execute(sql).fetchall()
    def test_failover_partial(self):
        self.call('run','demo','initial requirement',env={'MOCK_CODEX':'quota','MOCK_AGY':'check'})
        self.assertEqual(self.db('select agent,status from runs order by id'),[('codex','quota'),('agy','success')]); self.assertEqual(self.db('select status from tasks'),[('done',)]); self.assertEqual(len(self.db('select id from checkpoints')),4); self.assertEqual(len(self.db('select * from sessions')),2)
        self.assertEqual((self.repo/'partial.txt').read_text(),'preserved')
    def test_native_quota_handoff(self):
        c=self.home/'native-codex'; p=c/'sessions'/'rollout-test.jsonl'; p.parent.mkdir(parents=True)
        p.write_text('\n'.join(lines({'type':'session_meta','payload':{'id':SID,'cwd':str(self.repo)}},{'type':'event_msg','payload':{'type':'user_message','message':'original historical request'}},{'type':'response_item','payload':{'type':'message','role':'assistant','content':[{'type':'output_text','text':'native progress only'}]}}))+'\n')
        before=p.read_bytes(); self.cfg['history']={'codex_home':str(c),'agy_home':str(self.home/'missing-agy')}; self.save()
        self.call('run','demo','initial requirement',env={'MOCK_CODEX':'quota','MOCK_AGY':'check_native'})
        self.assertEqual(self.db('select agent,status,full_access from runs order by id'),[('codex','quota',1),('agy','success',1)])
        self.assertEqual(self.db('select agent,session_id from task_history'),[('codex',SID)])
        self.assertEqual(p.read_bytes(),before)
    def test_both_quota_then_resume(self):
        self.call('run','demo','test','--no-auto-wait',expected=2,env={'MOCK_CODEX':'quota','MOCK_AGY':'quota'}); self.assertEqual(self.db('select status from tasks'),[('paused_quota',)])
        self.call('quota','clear','agy'); self.call('resume','1'); self.assertEqual(self.db('select status from tasks'),[('done',)])
        self.assertEqual(self.db('select agent from runs order by id')[-1],('agy',))
    def route_fixture(self, gemini=1):
        return json.dumps({'groups':[{'name':name,'buckets':[{'window':'5h','remaining_fraction':1},{'window':'weekly','remaining_fraction':frac,'reset_time':time.time()+3600}]} for name,frac in [('Gemini Models',gemini),('Claude and GPT models',1)]]})
    def test_model_route_measured(self):
        self.call('run','demo','test','--no-auto-wait',env={'MOCK_CODEX':'quota','MOCK_ROUTES':self.route_fixture(0)})
        self.assertEqual(self.db('select agent,model,status from runs order by id'),[('codex','','quota'),('agy','claude-sonnet-5-5','success')])
        self.assertEqual(self.db("select reason from quota_state where agent='agy:Gemini Models'"),[('measured_quota',)])
    def test_model_route_retry(self):
        self.call('run','demo','test','--no-auto-wait',env={'MOCK_CODEX':'quota','MOCK_AGY':'gemini_quota','MOCK_ROUTES':self.route_fixture()})
        self.assertEqual(self.db('select agent,model,status from runs order by id'),[('codex','','quota'),('agy','gemini-4-carbon','quota'),('agy','claude-sonnet-5-5','success')])
        self.assertEqual(self.db("select count(*) from quota_state where agent='agy'"),[(0,)])
    def test_compaction_restart(self):
        self.call('new','demo','test'); self.call('attach','1','codex',SID)
        self.call('resume','1',env={'MOCK_CODEX':'compact'})
        self.assertEqual(self.db('select status from runs order by id'),[('compaction',),('success',)])
        self.assertEqual(self.db('select status from tasks'),[('done',)])
    def test_no_fallback_permission(self):
        self.call('run','demo','test',expected=1,env={'MOCK_CODEX':'error'}); self.assertEqual(len(self.db('select * from runs')),1)
    def test_review(self):
        self.call('run','demo','test',expected=2,env={'MOCK_CODEX':'review'}); self.call('resume','1'); self.assertEqual(self.db('select status from tasks'),[('done',)])
    def test_missing_terminal(self): self.call('run','demo','test',expected=1,env={'MOCK_CODEX':'missing'})
    def test_timeout(self):
        self.cfg['timeout_seconds']=1; self.save(); self.call('run','demo','test',expected=1,env={'MOCK_CODEX':'sleep'}); self.assertEqual(self.db('select status from runs'),[('timeout',)])
    def test_stale_recovery(self):
        self.call('new','demo','test')
        with closing(sqlite3.connect(self.home/'state-v6/runtime.db')) as c, c:
            c.execute("update tasks set status='running'"); c.execute("insert into runs(task_id,agent,status,started) values(1,'codex','running',?)",(time.time(),))
        self.call('resume','1',expected=2); self.assertEqual(self.db('select status from tasks'),[('interrupted',)]); self.call('resume','1','--ack-interrupted')
    def test_lock(self):
        with lock(self.home): self.call('status')
    def test_attach_and_fresh(self):
        self.call('new','demo','test'); self.call('attach','1','codex',SID); self.call('resume','1','--fresh'); self.assertEqual(self.db('select session_id from sessions'),[(SID,)])
    def test_doctor(self): self.call('doctor')
    def test_backup(self):
        dest=self.home/'copy.db'; self.call('backup','--output',str(dest)); self.call('backup','--output',str(dest),expected=1)
        with closing(sqlite3.connect(dest)) as c, c: self.assertEqual(c.execute('select name from projects').fetchone(),('demo',))
    def test_deploy_preserves_state(self):
        for i in range(2):
            p=subprocess.run([sys.executable,str(SOURCE/'scripts/deploy.py'),'--home',str(self.home),'--bin-dir',str(self.bin)],capture_output=True,text=True); self.assertEqual(p.returncode,0,p.stdout+p.stderr)
        self.assertEqual(len(list((self.home/'releases').iterdir())),1)
        p=subprocess.run([str(self.bin/'ai-agent'),'project','list'],env=self.env,capture_output=True,text=True); self.assertEqual(p.returncode,0,p.stderr); self.assertIn('demo',p.stdout)
        self.assertEqual(json.loads((self.home/'config.json').read_text()),self.cfg)

if __name__=='__main__': unittest.main()
