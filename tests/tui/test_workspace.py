import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from orchestrator import runtime
from orchestrator.engine import load_config
from orchestrator.state import State
from orchestrator.tui.services import Workspace
from orchestrator.tui.actions import ACTIONS,dispatch
from orchestrator.tui.workspace import events,submit,control
from orchestrator.tui.app import Center
from textual.widgets import TextArea


class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        project=root/'repo'
        subprocess.run(['git','init','-q',str(project)],check=True)
        subprocess.run(['git','-C',str(project),'-c','user.name=Test','-c','user.email=test@example.invalid',
                        'commit','--allow-empty','-qm','initial'],check=True)
        cfg=load_config(root)
        for a in cfg['agents']:
            cfg['agents'][a]['command']=[sys.executable,str(Path('tests/mock_agent.py').resolve()),a]
        (root/'config.json').write_text(json.dumps(cfg))
        self.ctx=Workspace(root,project,load_config(root),80)
        self.db=State(root)
        self.addCleanup(self.db.db.close)
        self.v=dict(prompt='Привіт\nСвіт?',request='id-1')

    def test_replay(self):
        ctx=self.ctx
        for _ in range(2):
            submit(ctx,self.v|{'draft':True})
        self.assertEqual(self.db.one('select count(*) from tasks')[0],1)
        for i in range(123):
            self.db.event(1,None,'ui.assistant_delta',json.dumps({'text':str(i)}))
        first=events(ctx,{'task':1})
        self.assertEqual(first.cursor,50)
        self.assertEqual(first.lines,(' › '+''.join(map(str,range(50))),))
        second=events(ctx,{'task':1,'after':first.cursor})
        self.assertEqual(second.cursor,100)
        self.assertFalse(set(first.lines)&set(second.lines))
        control(ctx,{'task':1},'pause')
        self.assertEqual(self.db.task(1)['status'],'paused')
        control(ctx,{'task':1},'stop')
        self.assertEqual(self.db.task(1)['status'],'cancelled')

    def test_foreign_and_untrusted(self):
        with self.assertRaises(ValueError):
            dispatch(ACTIONS['stop'],self.ctx,{'task':'1'},False)
        with self.assertRaises(ValueError):
            submit(self.ctx,self.v|{'file':'../config.json','prompt':''})
        with self.assertRaises(ValueError):
            submit(self.ctx,self.v|{'model':'made-up'})
        submit(self.ctx,self.v|{'draft':True})
        with self.db.db:
            self.db.db.execute("update projects set path='/elsewhere'")
        with self.assertRaises(ValueError):
            events(self.ctx,{'task':1})

    def test_detached_worker(self):
        with patch.dict(os.environ,MOCK_CODEX='quota',MOCK_AGY='check'):
            view=submit(self.ctx,self.v|{'prompt':'initial requirement'})
        self.assertEqual(view.follow,1)
        limit=time.monotonic()+25
        while time.monotonic()<limit and runtime.alive(self.db,1):
            time.sleep(.1)
        self.assertEqual(self.db.task(1)['status'],'done')
        self.assertEqual([r[0] for r in self.db.all('select agent from runs order by id')],['codex','agy'])
        submit(self.ctx,self.v|{'prompt':'initial requirement'})
        self.assertEqual(self.db.one('select count(*) from runs')[0],2)

    async def test_form(self):
        app=Center(self.ctx.root,self.ctx.cfg)
        app.path=self.ctx.path
        async with app.run_test(size=(40,18)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.click('#send')
            field=app.screen.query_one(TextArea)
            field.insert(self.v['prompt'])
            await pilot.click('#apply')
            self.assertEqual(field.text,self.v['prompt'])
            self.assertEqual(self.db.one('select count(*) from tasks')[0],0)
            await pilot.press('escape')
            self.assertEqual(len(app.screen_stack),1)

    async def test_cursor_and_switch(self):
        submit(self.ctx,self.v|{'draft':True})
        self.db.event(1,None,'output','first')
        app=Center(self.ctx.root,self.ctx.cfg)
        app.path=self.ctx.path
        async with app.run_test(size=(60,24)) as pilot:
            await app.workers.wait_for_complete()
            app.open_action('stream',values={'task':'1','after':''})
            await app.workers.wait_for_complete()
            self.assertEqual(app.cursor,1)
            self.db.event(1,None,'output','second')
            args={'task':'1','after':''}
            app.open_action('stream',values=args)
            await app.workers.wait_for_complete()
            self.assertEqual(args['after'],'1')
            self.assertEqual(app.cursor,2)
            other=self.ctx.root/'repo2'
            subprocess.run(['git','init','-q',str(other)],check=True)
            app.open_action('switch',values={'path':str(other)})
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.path,other)
            self.assertEqual(app.cursor,0)
            self.assertNotIn((other,'1'),app.cursors)

    def test_kill_reader_during_runtime(self):
        import pty
        import termios
        import select
        with patch.dict(os.environ,MOCK_CODEX='sleep'):
            submit(self.ctx,self.v)
        master,slave=pty.openpty()
        termios.tcsetwinsize(slave,(24,80))
        try:
            env=dict(os.environ,AI_ORCHESTRATOR_HOME=str(self.ctx.root),
                     PYTHONPATH=str(Path.cwd()))
            with subprocess.Popen([sys.executable,'-B','-m','orchestrator','tui'],
                                  stdin=slave,stdout=slave,stderr=slave,env=env,cwd=self.ctx.path) as ui:
                try:
                    data=b''
                    deadline=time.monotonic()+10
                    while time.monotonic()<deadline and b'running' not in data:
                        if select.select([master],[],[],.2)[0]:
                            data+=os.read(master,32768)
                    self.assertIn(b'\x1b[?1049h',data)
                    self.assertIn(b'running',data)
                finally:
                    ui.kill()
            self.assertTrue(runtime.alive(self.db,1))
            self.assertEqual(self.db.task(1)['status'],'running')
            self.assertTrue(events(self.ctx,{'task':1}).follow)
            self.assertEqual(self.db.one('select count(*) from runs')[0],1)
        finally:
            os.close(master)
            os.close(slave)
            if self.db.task(1)['status'] in runtime.ACTIVE:
                runtime.control(self.db,1,'stop')
            deadline=time.monotonic()+12
            while runtime.alive(self.db,1) and time.monotonic()<deadline:
                time.sleep(.1)
        self.assertFalse(runtime.alive(self.db,1))
