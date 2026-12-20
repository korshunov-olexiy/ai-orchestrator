import secrets
import contextlib, http.client, io, json, os, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import patch
from orchestrator import mcp
from orchestrator.engine import load_config
from orchestrator.mcp_server import Tools, Server, dispatch, MAX_OUTPUT
from orchestrator.routing import parse_models
TOKEN=secrets.token_urlsafe(32)
SOURCE=Path(__file__).resolve().parents[1]

class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name); self.repo=self.root/'repo with spaces'; self.repo.mkdir()
        subprocess.run(['git','init','-q',str(self.repo)],check=True)
        self.tools=Tools(self.repo)
    def tearDown(self): self.tools.close(); self.tmp.cleanup()
    def call(self,cmd,**kw): return self.tools.call('termux_command',{'command':cmd,**kw})
    def data(self,r): return json.loads(r['content'][0]['text'])
    def test_command(self):
        r=self.call('printf hello; printf err >&2; exit 7'); d=self.data(r)
        self.assertTrue(r['isError']); self.assertEqual((d['stdout'],d['stderr'],d['exit_code']),('hello','err',7))
    def test_cwd(self):
        sub=self.repo/'sub'; sub.mkdir(); (self.repo/'link').symlink_to(self.root)
        self.assertEqual(Path(self.data(self.call('pwd',cwd='sub'))['stdout'].strip()),sub)
        for p in ('..','link',str(self.root)): self.assertTrue(self.call('pwd',cwd=p)['isError'])
    def test_output_limit(self):
        d=self.data(self.call(f'{sys.executable} -c "print(\'x\'*200000)"')); self.assertEqual(len(d['stdout']),MAX_OUTPUT); self.assertTrue(d['truncated']['stdout'])
    def test_timeout(self):
        start=time.monotonic(); r=self.call('sleep 30',timeout=1); self.assertTrue(r['isError']); self.assertTrue(self.data(r)['timed_out']); self.assertLess(time.monotonic()-start,5)
    def test_gh_argv(self):
        fake=self.root/'gh'; fake.write_text('#!'+sys.executable+'\nimport sys,json,os\nprint(json.dumps([sys.argv[1:],os.getcwd()]))\n'); fake.chmod(0o700)
        with patch('orchestrator.mcp_server.shutil.which',return_value=str(fake)):
            r=self.tools.call('gh',{'args':['issue','list','a; echo bad']}); self.assertEqual(json.loads(self.data(r)['stdout']),[['issue','list','a; echo bad'],str(self.repo)])
            self.assertTrue(self.tools.call('gh',{'args':['auth','token']})['isError'])
    def test_invalid_args(self):
        for args in ({},{'command':'pwd','timeout':True},{'command':'pwd','extra':1}): self.assertTrue(self.tools.call('termux_command',args)['isError'])
    def test_token_not_inherited(self):
        with patch.dict(os.environ,{'AI_AGENT_MCP_TOKEN':TOKEN,'BRIDGE_TOKEN':TOKEN}): self.assertEqual(self.data(self.call('printf "%s%s" "$AI_AGENT_MCP_TOKEN" "$BRIDGE_TOKEN"'))['stdout'],'')
    def test_git_status(self): self.assertFalse(self.tools.call('git_status',{})['isError'])
    def test_protocol(self):
        self.assertEqual(dispatch(self.tools,{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18'}})['result']['protocolVersion'],'2025-06-18')
        self.assertIsNone(dispatch(self.tools,{'jsonrpc':'2.0','method':'notifications/initialized'}))
        self.assertEqual(dispatch(self.tools,{'jsonrpc':'2.0','id':2,'method':'unknown'})['error']['code'],-32601)
    def test_http(self):
        with Server(0,TOKEN,self.tools) as srv:
            t=threading.Thread(target=srv.serve_forever,daemon=True); t.start(); port=srv.server_address[1]
            def call(token=TOKEN,origin=None):
                c=http.client.HTTPConnection('127.0.0.1',port,timeout=3); h={'Authorization':'Bearer '+token,'Content-Type':'application/json'}
                if origin: h['Origin']=origin
                c.request('POST','/mcp',json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/list'}),h); r=c.getresponse(); d=r.read(); code=r.status; c.close(); return code,d
            try:
                self.assertEqual(call('wrong')[0],401); self.assertEqual(call(origin='https://evil.test')[0],403)
                self.assertEqual(len(json.loads(call()[1])['result']['tools']),14)
                with patch.object(mcp,'PORT',port): self.assertEqual(len(mcp.verify(TOKEN,self.repo,True)),14)
            finally: srv.shutdown(); t.join()
    def test_stdio(self):
        req=[{'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-03-26'}},{'jsonrpc':'2.0','method':'notifications/initialized'},{'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'termux_command','arguments':{'command':'printf stdio'}}}]
        p=subprocess.run([sys.executable,'-m','orchestrator.mcp_server','--project',str(self.repo)],cwd=SOURCE,input='\n'.join(map(json.dumps,req))+'\n',capture_output=True,text=True,timeout=8)
        self.assertEqual(p.returncode,0,p.stderr); lines=[json.loads(x) for x in p.stdout.splitlines()]; self.assertEqual(len(lines),2); self.assertEqual(self.data(lines[1]['result'])['stdout'],'stdio')

class SetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.root=Path(self.tmp.name); self.repo=self.root/'repo'; self.repo.mkdir(); self.runtime=self.root/'runtime'; self.runtime.mkdir(); self.config=self.root/'mcp_config.json'; self.cfg=load_config(self.runtime); self.calls=[]; self.added=False
        subprocess.run(['git','init','-q',str(self.repo)],check=True)
    def cli(self,spec,args,cwd,token=None):
        self.calls.append(args)
        if args==['mcp','list']: out='ai-termux http' if spec==self.cfg['agents']['agy'] or self.added else 'No MCP servers configured yet.'
        elif args==['mcp','add','--help']: out='--bearer-token-env-var'
        elif args[1]=='add': self.added=True; out='Added'
        elif args[-1]=='--json': out=''
        else: out=f'ai-termux\n  url: {mcp.URL}\n  bearer_token_env_var: {mcp.TOKEN_ENV}\n  enabled: true'
        return subprocess.CompletedProcess(args,0,out,'')
    def setup_bridge(self):
        with patch.object(mcp,'agy_config',return_value=self.config),patch.object(mcp,'cli_call',side_effect=self.cli),contextlib.redirect_stdout(io.StringIO()): mcp.setup(self.runtime,self.cfg,self.repo)
    def test_blank_json_retry(self):
        self.config.write_text(' \n'); self.setup_bridge(); token=mcp.settings(self.runtime)['token']; self.setup_bridge()
        self.assertEqual(token,mcp.settings(self.runtime)['token']); self.assertTrue(mcp.settings(self.runtime)['configured']); self.assertEqual((self.runtime/'agy-mcp-before-v4.json').read_text(),' \n'); self.assertEqual(sum(a[1]=='add' and '--help' not in a for a in self.calls),1); self.assertTrue(all(token not in ' '.join(a) for a in self.calls))
    def test_invalid_json(self):
        self.config.write_text('{broken')
        with self.assertRaisesRegex(RuntimeError,'Некоректний JSON'): self.setup_bridge()
        self.assertEqual(self.config.read_text(),'{broken'); self.assertEqual(self.calls,[])
    def test_preserve_other_server(self):
        self.config.write_text(json.dumps({'mcpServers':{'termux-bridge':{'url':'old'},'other':{'command':'test'}}})); self.setup_bridge(); self.assertEqual(set(mcp.servers(mcp.read_json(self.config))),{'other','termux-bridge','ai-termux'})
    def test_project_conflict(self):
        mcp.atomic_json(mcp.project_config(self.repo),{'mcpServers':{'ai-termux':{'command':'bad'}}})
        with self.assertRaisesRegex(RuntimeError,'власний'): self.setup_bridge()
        self.assertFalse(self.config.exists())
    def test_two_projects_and_safe(self):
        self.setup_bridge(); second=self.root/'second'; second.mkdir(); subprocess.run(['git','init','-q',str(second)],check=True)
        with patch.object(mcp,'agy_config',return_value=self.config),patch.object(mcp,'codex_entry',return_value=True):
            for repo in (self.repo,second):
                with mcp.managed(self.runtime,self.cfg,repo,required=True,execute=True) as env: self.assertIn(mcp.TOKEN_ENV,env); self.assertTrue(mcp.port_busy())
                self.assertFalse(mcp.port_busy())
            with mcp.managed(self.runtime,self.cfg,self.repo,False) as env:
                token=env[mcp.TOKEN_ENV]
                self.assertEqual({t['name'] for t in mcp.rpc(token,'tools/list')['tools']},{'git_status','project_info'})
                denied=mcp.rpc(token,'tools/call',{'name':'termux_command','arguments':{'command':'touch blocked'}})
                self.assertTrue(denied['isError'])
                self.assertFalse((self.repo/'blocked').exists())
                with self.assertRaisesRegex(RuntimeError,'зайнятий'),mcp.managed(self.runtime,self.cfg,second,True): pass
    def test_real_bridge_during_failover(self):
        from orchestrator.state import State
        from orchestrator.engine import run_task
        self.setup_bridge()
        fake=self.root/'agent.py'
        fake.write_text("""import http.client,json,os,sys
from pathlib import Path
agent=sys.argv[1]
conn=http.client.HTTPConnection('127.0.0.1',18766,timeout=5)
req={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'termux_command','arguments':{'command':'pwd'}}}
conn.request('POST','/mcp',json.dumps(req),{'Authorization':'Bearer '+os.environ['AI_AGENT_MCP_TOKEN'],'Content-Type':'application/json'})
r=conn.getresponse(); assert r.status==200
v=json.loads(r.read())['result']; assert not v['isError']; assert Path(json.loads(v['content'][0]['text'])['stdout'].strip()).samefile(Path.cwd()); conn.close()
if agent=='codex':
    Path('partial.txt').write_text('preserved')
    print(json.dumps({'type':'thread.started','thread_id':'12345678-1234-1234-1234-123456789abc'}))
    print(json.dumps({'type':'turn.failed','error':{'message':'usage_limit_reached'}})); sys.exit(1)
else:
    import re
    prompt=sys.argv[-1]
    assert 'test MCP' in prompt and 'partial.txt' in prompt and Path('partial.txt').read_text()=='preserved'
    ack=re.search('HANDOFF_ACK: [0-9a-f]+',prompt)[0]
    print(json.dumps({'event':'result','result':{'status':'SUCCESS','conversation_id':'87654321-4321-4321-4321-cba987654321','response':ack+chr(10)+'ORCHESTRATOR_STATUS: DONE'}}))
""")
        self.cfg['agy_auto_models']=False; self.cfg['live_output']=False
        for a in ('codex','agy'): self.cfg['agents'][a].update(command=[sys.executable,str(fake),a],env={'AI_ORCHESTRATOR_TEST':'1'})
        state=State(self.runtime)
        try:
            pid=state.write('INSERT INTO projects(name,path) VALUES(?,?)',('repo',str(self.repo)))
            tid=state.create(pid,'test MCP')
            with patch.object(mcp,'agy_config',return_value=self.config),patch.object(mcp,'codex_entry',return_value=True):
                self.assertEqual(run_task(state,tid,self.cfg,['codex','agy'],True,False),0)
            self.assertEqual([tuple(r) for r in state.all('SELECT agent,status FROM runs ORDER BY id')],[('codex','quota'),('agy','success')]); self.assertFalse(mcp.port_busy())
            row=state.one('SELECT * FROM failover_transitions')
            self.assertEqual((row['mode'],row['status'],row['ack']),('synthetic_test','destination_completed',1))
            self.assertTrue(json.loads(row['manifest'])['continuous'])
            from scripts import release_readiness as rr
            state.write('UPDATE tasks SET result=0 WHERE id=?',(tid,))
            report=rr.quota_events(self.runtime)[0]
            self.assertEqual(report['review'],'incomplete')
            self.assertEqual({k for k,v in report['checks'].items() if not v},{'automatic','providers'})
            with patch.object(rr.provenance,'BUILD','other'):
                self.assertFalse(rr.quota_events(self.runtime)[0]['checks']['build'])
            (state.data/'logs/run-00000002/prompt.txt').write_text('changed')
            self.assertNotIn('checks',rr.quota_events(self.runtime)[0])
            self.assertFalse(state.one("SELECT 1 FROM jobs WHERE state='running'"))
        finally: state.close()
    def test_space_models(self):
        self.assertEqual(parse_models('ERROR: logging before google.Init\ngemini-4-neon-high             Gemini 4 Neon (High)\nclaude-sonnet-5-5-high          Claude Sonnet 5.5 (High)'),['gemini-4-neon-high','claude-sonnet-5-5-high'])

if __name__=='__main__': unittest.main()
