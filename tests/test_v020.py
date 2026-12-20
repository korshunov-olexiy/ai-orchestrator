import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from orchestrator.adapters import parse
from orchestrator.cli import parser,agent_order
from orchestrator.console import attach_native, current_project, search_memory
from orchestrator.engine import context_prompt,load_config
from orchestrator.history import discover, codex_messages
from orchestrator.quota import parse_usage,blocked_until
from orchestrator.state import State

SID='10000000-0000-4000-8000-000000000001'
AID='20000000-0000-4000-8000-000000000002'

def write_jsonl(p,values):
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(''.join(json.dumps(v)+'\n' for v in values),encoding='utf-8')

class NewTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.base=Path(self.tmp.name); self.repo=self.base/'repo'; self.repo.mkdir(); self.runtime=self.base/'runtime'; self.runtime.mkdir(); self.state=State(self.runtime)
        subprocess.run(['git','init','-q',str(self.repo)],check=True)
        self.project=current_project(self.state,self.repo)
        self.cfg=load_config(self.runtime); self.cfg['history']={'codex_home':str(self.base/'codex'),'agy_home':str(self.base/'agy')}
    def tearDown(self): self.state.close(); self.tmp.cleanup()
    def codex(self,workspace=None):
        path=self.base/'codex/sessions/2026/12/rollout-test.jsonl'
        write_jsonl(path,[{'type':'session_meta','payload':{'id':SID,'cwd':str(workspace or self.repo)}},{'type':'response_item','payload':{'type':'message','role':'user','content':[{'type':'input_text','text':'injected instructions'}]}},{'type':'event_msg','payload':{'type':'user_message','message':'repair login'}},{'type':'response_item','payload':{'type':'message','role':'user','content':[{'type':'input_text','text':'repair login'}]}},{'type':'response_item','payload':{'type':'reasoning','encrypted_content':'hidden'}},{'type':'response_item','payload':{'type':'message','role':'assistant','content':[{'type':'output_text','text':'login repaired; test pending'}]}}]); return path
    def agy(self):
        path=self.base/'agy/brain'/AID/'.system_generated/logs/transcript_full.jsonl'
        write_jsonl(path,[{'type':'USER_INPUT','source':'USER_EXPLICIT','content':'<USER_REQUEST>Fix graphics</USER_REQUEST><metadata>exclude</metadata>'},{'type':'PLANNER_RESPONSE','status':'DONE','content':'graphics fixed','thinking':'exclude'}]); write_jsonl(self.base/'agy/history.jsonl',[{'conversationId':AID,'workspace':str(self.repo)}]); return path
    def test_defaults(self):
        a=parser().parse_args(['start']); self.assertIsNone(a.full_access); self.assertTrue(self.cfg['full_access']); self.assertTrue(self.cfg['auto_wait']); self.assertEqual(agent_order(a,self.cfg),['codex','agy']); self.assertFalse(parser().parse_args(['start','--safe']).full_access)
    def test_config_v1(self):
        (self.runtime/'config.json').write_text(json.dumps({'order':['agy','codex'],'timeout_seconds':99}))
        c=load_config(self.runtime); self.assertEqual(c['order'],['agy','codex']); self.assertTrue(c['full_access']); self.assertEqual(c['timeout_seconds'],99)
    def test_v6_reopen(self):
        self.state.close(); self.state=State(self.runtime); self.assertEqual(self.state.one('PRAGMA user_version')[0],6); self.assertEqual(self.state.project('repo')['path'],str(self.repo))
    def test_codex_import(self):
        p=self.codex(); before=p.read_bytes(); items=discover(str(self.repo),self.cfg); self.assertEqual(len(items),1)
        tid=attach_native(self.state,self.project,items[0],prompt='finish tests',cfg=self.cfg)
        snap={'root':str(self.repo),'branch':'main'}; text=context_prompt(self.state,self.state.task(tid),snap,'agy',18000)
        self.assertIn('login repaired',text); self.assertIn('repair login',text); self.assertNotIn('injected instructions',text); self.assertNotIn('hidden',text); self.assertEqual(p.read_bytes(),before)
        self.assertEqual(self.state.one('SELECT session_id FROM sessions')[0],SID)
        self.assertTrue(search_memory(self.state,self.project,'repair login'))
    def test_ambiguous_project_excluded(self):
        other=self.base/'other'; other.mkdir(); self.codex(other); self.assertFalse(discover(str(self.repo),self.cfg))
    def test_agy_import(self):
        p=self.agy(); before=p.read_bytes(); items=discover(str(self.repo),self.cfg,include_messages=True); self.assertEqual(items[0].messages,[('user','Fix graphics'),('assistant','graphics fixed')]); self.assertEqual(p.read_bytes(),before)
    def test_partial_record(self):
        p=self.codex(); p.open('ab').close()
        with p.open('ab') as f: f.write(b'{bad partial')
        msgs,n=codex_messages(p); self.assertEqual(len(msgs),2); self.assertEqual(n,1)
    def test_fts_uk(self):
        self.state.write("INSERT INTO memory_items(project_id,created,body,kind,source,trust) VALUES(?,?,?,'decision','user','user')",(self.project['id'],time.time(),'добра пам’ять')); self.assertTrue(search_memory(self.state,self.project,'пам’ять'))
    def test_usage(self):
        now=time.time(); data={'status':'SUCCESS','num_turns':0,'command':{'name':'usage','data':{'groups':[{'name':'Gemini Models','buckets':[{'window':'5h','remaining_fraction':0,'reset_time':now+20},{'window':'weekly','remaining_fraction':0,'reset_time':(now+100)*1000}]}]}}}
        g=parse_usage(data,'Gemini Models'); self.assertAlmostEqual(blocked_until(g,now),now+100,places=3); self.assertFalse(parse_usage(data,'Claude and GPT Models')); data['num_turns']=1; self.assertFalse(parse_usage(data))
    def test_codex_epoch(self):
        reset=int(time.time()+3600); o=parse('codex',[json.dumps({'type':'turn.failed','error':{'message':'usage_limit_reached','resets_at':reset}})],'',1); self.assertEqual(o.reset_at,reset)

if __name__=='__main__': unittest.main()
