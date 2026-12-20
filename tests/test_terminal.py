import contextlib
import io
import json
import os
from pathlib import Path
import pty
import select
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from orchestrator import renderer as ui,usage,runtime
from orchestrator.engine import load_config
from orchestrator.state import State
try: import test_v060
except ModuleNotFoundError: from tests import test_v060


class TTY(io.StringIO):
    def isatty(self): return True


class Presentation(unittest.TestCase):
    setUp=test_v060.Supervisor.setUp
    call=test_v060.Supervisor.call

    def set_mode(self,name):
        self.cfg['ui']['mode']=name
        self.cfg['usage']['enabled']=False
        (self.state.root/'config.json').write_text(json.dumps(self.cfg))

    def test_group(self):
        self.set_mode('compact')
        out=TTY()
        with patch.dict(os.environ,{'TERM':'xterm'}),contextlib.redirect_stdout(out):
            os.environ.pop('NO_COLOR',None)
            with ui.Renderer(self.state,1,False,self.cfg) as display:
                for _ in range(500):
                    display.render(ui.UIEvent('tool_started','read_file'))
                    display.render(ui.UIEvent('tool_completed','read_file'))
                display.render(ui.UIEvent('tool_failed','test failure'))
                display.render(ui.UIEvent('system_warning','uncertain'))
                display.render(ui.UIEvent('agent_switched','codex → agy'))
        self.assertEqual(len(out.getvalue().splitlines()),4)
        for word in ['500','test failure','uncertain','→']: self.assertIn(word,out.getvalue())

    def test_message(self):
        self.set_mode('compact')
        value='\n```python\n    print("Привіт 🌱")\n```\n'+'я'*120000
        tid=self.state.create(self.pid,'message')
        writer=runtime.Output(self.state,tid)
        writer.ui_event('assistant_message',value+'\033[2J')
        self.assertNotIn('\\u001b',self.state.one("SELECT detail FROM events WHERE kind='ui.assistant_message'")[0])
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()) as stream:
                runtime.follow(self.state,tid,watch=False)
                self.assertEqual(stream.getvalue().count(value),1)
                self.assertNotIn('\033',stream.getvalue())

    def test_pty_resize(self):
        master,slave=pty.openpty()
        self.addCleanup(os.close,master)
        self.addCleanup(os.close,slave)
        import termios,fcntl,struct
        self.set_mode('compact')
        tid=self.state.create(self.pid,'pty')
        with os.fdopen(os.dup(slave),'w') as stream,contextlib.redirect_stdout(stream),patch.dict(os.environ,{'TERM':'xterm'}):
            os.environ.pop('NO_COLOR',None)
            def dimensions(w):
                fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',24,w,0,0))
                return os.get_terminal_size(slave)
            with ui.Renderer(self.state,tid,True,self.cfg) as display:
                for w in (38,112,52):
                    with patch('shutil.get_terminal_size',return_value=dimensions(w)):
                        rows=display.panel()
                        self.assertTrue(all(ui.cells(x)<w for x in rows))
                        display.last_tick=0
                        display.tick()
                display.render(ui.UIEvent('assistant_message','готово','codex',1))
                display.render(ui.UIEvent('assistant_message','завершено','agy',2,'gemini-test'))
            os.environ['NO_COLOR']='1'
            self.assertEqual(ui.mode(self.cfg['ui']),'plain')
        os.set_blocking(master,False)
        chunks=[]
        deadline=time.monotonic()+2.0
        while time.monotonic()<deadline:
            ready,_,_=select.select([master],[],[],0.05)
            if not ready:
                if chunks: break
                continue
            try:
                part=os.read(master,8192)
            except OSError:
                break
            if not part: break
            chunks.append(part)
        output=b''.join(chunks).decode(errors='replace')
        self.assertIn('\033[2K',output)
        self.assertIn('Codex',output)
        self.assertIn('Antigravity',output)
        self.assertIn('gemini-test',output)
        self.assertEqual(ui.cells('я界🌱'),5)

    def test_real_cursor_mock_cli(self):
        self.set_mode('compact')
        self.cfg['agents']['codex']['env']['MOCK_CODEX']='quota'
        self.cfg['bridge']['auto_start']=False
        (self.state.root/'config.json').write_text(json.dumps(self.cfg))
        self.call('start','initial requirement','--detach')
        with contextlib.redirect_stdout(io.StringIO()) as transcript:
            self.assertEqual(runtime.follow(self.state,1,interactive=True),0)
        self.assertIn('Antigravity',transcript.getvalue())
        rows=self.state.all("""SELECT r.agent,e.kind,e.detail FROM events e JOIN runs r
                 ON e.run_id=r.id WHERE e.kind LIKE 'ui.%' ORDER BY e.id""")
        self.assertEqual({r[0] for r in rows},{'agy','codex'})
        self.assertTrue(all('\033' not in json.loads(r[2])['text'] for r in rows))
        for _ in range(2):
            self.state.viewed={}
            with contextlib.redirect_stdout(io.StringIO()) as screen:
                for _ in range(2): runtime.follow(self.state,1,interactive=True)
            self.assertEqual(screen.getvalue().count('ORCHESTRATOR_STATUS: DONE'),1)

    def test_modes(self):
        ui.preference(self.state.root,self.cfg,'mode','minimal')
        self.assertEqual(load_config(self.state.root)['ui']['mode'],'minimal')
        with patch.dict(os.environ,{'TERM':'dumb'}),contextlib.redirect_stdout(TTY()):
            self.assertEqual(ui.mode(self.cfg['ui']),'plain')


class Usage(unittest.TestCase):
    def test_status(self):
        for n in (0,100,None):
            r=usage.UsageSnapshot('codex','Codex','weekly',n,None,12,20,'test')
            self.assertEqual(r.status(13),{0:'exhausted',100:'fresh',None:'unknown'}[n])
            self.assertIn(r.status(25),('stale','unknown'))
        self.assertEqual(usage.percent(None),'?')
        self.assertEqual(usage.crossed(31,5,[30,15,5,0]),5)
        self.assertIsNone(usage.crossed(5,4,[30,15,5,0]))

    def test_context(self):
        row={'payload':dict(type='token_count',info={'model_context_window':200,
             'total_token_usage':{'total_tokens':860},'last_token_usage':{'total_tokens':80}})}
        self.assertEqual(usage.context_sample([row])['tokens'],80)
        self.assertFalse(usage.context_sample([row,dict(type='compacted')]))

    def test_singleflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            cfg=load_config(root)
            watchers=[usage.Monitor(root,cfg) for _ in range(4)]
            for m in watchers: self.addCleanup(m.close)
            old=usage.UsageSnapshot('codex','Codex','5h',2,None,1,2,'test')
            with patch.object(usage,'probe',return_value=[old]) as probe:
                workers=[threading.Thread(target=m.update,args=('codex',True)) for m in watchers]
                for w in workers: w.start()
                for w in workers: w.join()
                self.assertEqual(probe.call_count,1)
            with patch('time.time',return_value=time.time()+500),patch.object(usage,'probe',side_effect=TimeoutError):
                watchers[0].update('codex',True)
                self.assertEqual(next(watchers[0].rows()).observed_at,1)

    def test_app_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'server.py'
            path.write_text("""import json,sys
for op in ['initialize','initialized','account/rateLimits/read']:
 m=json.loads(input())
 assert m['method']==op
 if 'id' in m: print(json.dumps(dict(id=m['id'],result={'rateLimits':{'primary':{'usedPercent':0,'windowDurationMins':300}}})),flush=True)
""")
            cmd=[sys.executable,str(path)]
            start=len(os.listdir('/proc/self/fd'))
            result=usage.codex_limits(cmd)
            self.assertEqual(next(usage.snapshots('codex',result,0,120)).remaining_percent,100)
            path.write_text('import time; time.sleep(5)')
            with self.assertRaises(TimeoutError): usage.codex_limits(cmd,.2)
            path.write_text('print(\'{"id":1,"error":{}}\',flush=True)')
            with self.assertRaises(ValueError): usage.codex_limits(cmd)
            self.assertEqual(len(os.listdir('/proc/self/fd')),start)


class InputLifecycle(unittest.TestCase):
    setUp=test_v060.Supervisor.setUp

    def test_close_and_detach(self):
        import subprocess,signal
        master,slave=pty.openpty()
        self.addCleanup(os.close,master)
        self.addCleanup(os.close,slave)
        self.cfg['usage']['enabled']=False
        self.cfg['bridge']['auto_start']=False
        (self.state.root/'config.json').write_text(json.dumps(self.cfg))
        env=dict(self.env,TERM='xterm')
        env.pop('NO_COLOR',None)
        p=subprocess.Popen(self.cmd,env=env,stdin=slave,stdout=slave,stderr=slave,
                           cwd=self.repo,start_new_session=True)
        def wait_for(text):
            data=b''
            end=time.monotonic()+10
            while time.monotonic()<end:
                if select.select([master],[],[],.2)[0]:
                    data+=os.read(master,8192)
                    if text.encode() in data: return
            self.fail(text)
        try:
            wait_for('ai-agent ›')
            os.write(master,b'hello\n')
            wait_for('FULL ACCESS')
            os.kill(p.pid,signal.SIGINT)
            wait_for('ai-agent ›')
            end=time.monotonic()+15
            while time.monotonic()<end:
                task=self.state.one('SELECT status FROM tasks')
                if task and task[0]=='done': break
                time.sleep(.1)
            self.assertEqual(task[0],'done')
            p.terminate()
            self.assertEqual(p.wait(5),143)
        finally:
            if p.poll() is None: p.kill()
            p.wait()


class SessionsDirectoryTests(unittest.TestCase):
    def setUp(self):
        import subprocess
        self.tmp=tempfile.TemporaryDirectory()
        self.base=Path(self.tmp.name)
        self.repo=self.base/'repo'; self.repo.mkdir()
        self.other=self.base/'other'; self.other.mkdir()
        for d in (self.repo,self.other):
            subprocess.run(['git','init','-q',str(d)],check=True)
        self.runtime=self.base/'runtime'; self.runtime.mkdir()
        self.state=State(self.runtime)
        from orchestrator.console import current_project
        self.project=current_project(self.state,self.repo)
        self.other_project=current_project(self.state,self.other)
        self.cfg=load_config(self.runtime)
        self.codex_home=self.base/'codex'
        self.agy_home=self.base/'agy'
        self.cfg['history']={'codex_home':str(self.codex_home),'agy_home':str(self.agy_home)}

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def write_jsonl(self,path,rows):
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows),encoding='utf-8')

    def test_strict_directory_filtering_and_previews(self):
        from orchestrator.history import discover
        from orchestrator.console import show_native
        sid_ok='11111111-1111-4111-8111-111111111111'
        sid_moved='22222222-2222-4222-8222-222222222222'
        sid_idx='33333333-3333-4333-8333-333333333333'
        sid_other_db='44444444-4444-4444-8444-444444444444'
        sid_nested='99999999-9999-4999-8999-999999999999'
        nested=self.repo/'nested-independent'; nested.mkdir()
        import subprocess
        subprocess.run(['git','init','-q',str(nested)],check=True)
        self.write_jsonl(self.codex_home/'sessions/2026/12/rollout-nested.jsonl',[
            {'type':'session_meta','payload':{'id':sid_nested,'cwd':str(nested)}},
            {'type':'event_msg','payload':{'type':'user_message','message':'Вкладений інший репозиторій'}},
        ])
        wrapped=(
            'Для кожного виклику ai-termux вкажи run_id=abc123\n'
            'MCP ai-termux доступний: termux_command.\n\n'
            'Виконуй лише доручення користувача.\n'
            '=== ПОЧАТКОВЕ ЗАВДАННЯ КОРИСТУВАЧА ===\n'
            'Перевір фільтрацію сесій без секретів sk-12345678901234\n'
            '=== СТАН ПРОЄКТУ ===\nbranch=dev'
        )
        self.write_jsonl(self.codex_home/'sessions/2026/12/rollout-ok.jsonl',[
            {'type':'session_meta','payload':{'id':sid_ok,'cwd':str(self.repo),'runtime_workspace_roots':[str(self.repo)]}},
            {'type':'event_msg','payload':{'type':'user_message','message':wrapped}},
        ])
        self.write_jsonl(self.codex_home/'sessions/2026/12/rollout-moved.jsonl',[
            {'type':'session_meta','payload':{'id':sid_moved,'cwd':str(self.repo)}},
            {'type':'event_msg','payload':{'type':'user_message','message':'Спочатку тут'}},
            {'type':'turn_context','payload':{'cwd':str(self.other)}},
        ])
        self.write_jsonl(self.codex_home/'sessions/2026/12/rollout-idx.jsonl',[
            {'type':'session_meta','payload':{'id':sid_idx,'cwd':str(self.repo)}},
        ])
        self.write_jsonl(self.codex_home/'session_index.jsonl',[
            {'id':sid_idx,'thread_name':'Індексований короткий запит'},
        ])
        self.write_jsonl(self.codex_home/'sessions/2026/12/rollout-db-conflict.jsonl',[
            {'type':'session_meta','payload':{'id':sid_other_db,'cwd':str(self.repo)}},
            {'type':'event_msg','payload':{'type':'user_message','message':'Чужий діалог у БД'}},
        ])
        other_tid=self.state.create(self.other_project['id'],'other task')
        self.state.session(other_tid,'codex',sid_other_db)

        aid_ok='55555555-5555-4555-8555-555555555555'
        aid_internal='66666666-6666-4666-8666-666666666666'
        aid_moved='77777777-7777-4777-8777-777777777777'
        for aid,req in (
            (aid_ok,'Онови список /sessions для поточного каталогу'),
            (aid_internal,'Внутрішній субагент не має з’являтися'),
            (aid_moved,'Сесія перейшла в інший репозиторій'),
        ):
            self.write_jsonl(
                self.agy_home/'brain'/aid/'.system_generated/logs/transcript_full.jsonl',
                [{'type':'USER_INPUT','source':'USER_EXPLICIT','status':'DONE',
                  'content':f'<USER_REQUEST>{req}</USER_REQUEST>'}],
            )
        self.write_jsonl(self.agy_home/'history.jsonl',[
            {'conversationId':aid_ok,'workspace':str(self.repo)},
            {'conversationId':aid_moved,'workspace':str(self.repo)},
            {'conversationId':aid_moved,'workspace':str(self.other)},
        ])
        meta_path=self.agy_home/'cache/conversation_metadata.json'
        meta_path.parent.mkdir(parents=True,exist_ok=True)
        meta_path.write_text(json.dumps({'conversations':{
            aid_ok:{'is_internal':False,'summary':{
                'Preview':'Для кожного виклику ai-termux вкажи run_id=123',
                'WorkspaceURIs':[self.repo.resolve().as_uri()],
            }},
            aid_internal:{'is_internal':True,'summary':{'Internal':True,'WorkspaceURIs':[self.repo.resolve().as_uri()]}},
        }}),encoding='utf-8')

        items=discover(str(self.repo),self.cfg,state=self.state,project_id=self.project['id'])
        by_sid={x.sid:x for x in items}
        self.assertEqual(set(by_sid),{sid_ok,sid_idx,aid_ok})
        self.assertIn('Перевір фільтрацію сесій без секретів [приховано]',by_sid[sid_ok].preview)
        self.assertNotIn('sk-123456',by_sid[sid_ok].preview)
        self.assertNotIn('ПОЧАТКОВЕ ЗАВДАННЯ',by_sid[sid_ok].preview)
        self.assertEqual(by_sid[sid_idx].preview,'Індексований короткий запит')
        self.assertEqual(by_sid[aid_ok].preview,'Онови список /sessions для поточного каталогу')

        buf=io.StringIO()
        with patch('shutil.get_terminal_size',return_value=os.terminal_size((64,24))),contextlib.redirect_stdout(buf):
            show_native(items)
        rendered=buf.getvalue()
        self.assertIn(sid_ok[:8],rendered)
        self.assertNotIn(sid_ok,rendered)
        self.assertIn('Перевір фільтрацію сесій',rendered)
        self.assertIn('Онови список /sessions',rendered)
        from orchestrator.console import show_native_detail
        dbuf=io.StringIO()
        with contextlib.redirect_stdout(dbuf):
            show_native_detail(by_sid[sid_ok])
        self.assertIn(sid_ok,dbuf.getvalue())

    def test_same_project_reattach_and_cross_project_guard(self):
        from orchestrator.history import NativeSession,discover
        from orchestrator.console import attach_native,show_native
        sid='88888888-8888-4888-8888-888888888888'
        path=self.codex_home/'sessions/2026/12/rollout-reattach.jsonl'
        self.write_jsonl(path,[
            {'type':'session_meta','payload':{'id':sid,'cwd':str(self.repo)}},
            {'type':'event_msg','payload':{'type':'user_message','message':'Початковий запит діалогу'}},
            {'type':'response_item','payload':{'type':'message','role':'assistant','content':[{'type':'output_text','text':'готово'}]}},
        ])
        first=discover(str(self.repo),self.cfg,state=self.state,project_id=self.project['id'])[0]
        self.assertIsNone(first.conversation_id)
        t1=attach_native(self.state,self.project,first,prompt='Перше продовження',cfg=self.cfg)
        self.state.task_status(t1,'running')
        self.state.task_status(t1,'done')
        cid=self.state.task(t1)['conversation_id']

        again=discover(str(self.repo),self.cfg,state=self.state,project_id=self.project['id'])[0]
        self.assertEqual(again.conversation_id,cid)
        self.assertEqual(again.task_status,'done')
        buf=io.StringIO()
        with contextlib.redirect_stdout(buf):
            show_native([again])
        self.assertIn(f'діалог #{cid} (done)',buf.getvalue())

        t2=attach_native(self.state,self.project,again,prompt='Друге продовження тієї ж сесії',cfg=self.cfg)
        self.assertNotEqual(t1,t2)
        self.assertEqual(self.state.task(t2)['conversation_id'],cid)

        before_count=self.state.one('SELECT count(*) FROM tasks')[0]
        with self.assertRaises(ValueError):
            attach_native(self.state,self.other_project,again,prompt='Спроба з іншого каталогу',cfg=self.cfg)
        foreign=NativeSession('codex',sid,path,str(self.other),time.time(),[])
        with self.assertRaises(ValueError):
            attach_native(self.state,self.other_project,foreign,prompt='Спроба чужої прив’язки',cfg=self.cfg)
        self.assertEqual(self.state.one('SELECT count(*) FROM tasks')[0],before_count)


if __name__=='__main__': unittest.main()
