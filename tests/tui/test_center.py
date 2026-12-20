import os
import pty
import signal
import select
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.engine import load_config
from orchestrator.state import State
from orchestrator.tui.app import Center
from orchestrator.tui.actions import ACTIONS
from orchestrator.tui.services import Workspace, safe, tasks
from textual.widgets import Input, OptionList


class Foundation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        subprocess.run(['git','init','-q',tmp.name],check=True)
        self.cfg=load_config(self.root)

    async def test_navigation(self):
        app=Center(self.root,self.cfg)
        app.path=self.root
        started=time.monotonic()
        async with app.run_test(size=(32,12)) as pilot:
            await app.workers.wait_for_complete()
            print('startup',round(time.monotonic()-started,3),flush=True)
            for path in ('status','smaps_rollup'):
                try:
                    print([l for l in Path('/proc/self',path).read_text().splitlines()
                           if l.startswith(('VmRSS:', 'Pss:', 'Private_Clean:', 'Private_Dirty:'))])
                except OSError:
                    print('unavailable',path)
            self.assertFalse((self.root/'state-v6').exists())
            for width,height in [(32,12),(40,18),(60,24),(80,24),(96,32),(120,40),(32,12)]:
                await pilot.resize_terminal(width,height)
                await pilot.pause()
                self.assertEqual(app.query_one("#menu").display,width>=96,(width,app.size))
                self.assertEqual(app.query_one('#info').display,width>=120)
                self.assertGreater(app.query_one('#rows').size.height,1)
            await pilot.press('ctrl+p')
            app.screen.query_one(Input).value='квт'
            await pilot.pause()
            self.assertEqual([o.id for o in app.screen.query_one(OptionList).options][:2],["quota","limits"])
            await pilot.press('enter')
            self.assertEqual(app.current,'quota')
            await pilot.press('escape')
            self.assertEqual(app.current,'status')
            await pilot.click('#drawer')
            await pilot.press('down','enter','enter')
            self.assertEqual(app.current,'tasks')
            self.assertEqual(len(app.screen_stack),1)

    def test_pages(self):
        db=State(self.root)
        self.addCleanup(db.db.close)
        with db.db:
            db.db.execute('insert into projects values(1,"one",?)',(str(self.root),))
            db.db.execute('insert into projects values(2,"two","/nonexistent")')
        for _ in range(51):
            db.create(1,'текст')
        db.create(2,'інший')
        page=tasks(Workspace(self.root,self.root,self.cfg,60))
        self.assertEqual(len(page.lines),50)
        self.assertTrue(page.lines[0].startswith('#51 '))
        self.assertEqual(len(tasks(Workspace(self.root,self.root,self.cfg,60,page.before)).lines),1)
        self.assertNotIn('\x1b',safe('\x1b]52;c;X\x07[link]'))
        self.assertTrue(ACTIONS['tasks'].matches('завд'))

    def test_pipe(self):
        proc=subprocess.run([sys.executable,'-B','-m','orchestrator','tui'],capture_output=True)
        self.assertEqual(proc.returncode,2)
        self.assertNotIn(b'\x1b',proc.stderr+proc.stdout)
        self.assertIn(b'--classic',proc.stderr)

    def test_pty(self):
        for sig in (signal.SIGINT,signal.SIGTERM,None):
            master,slave=pty.openpty()
            termios.tcsetwinsize(slave,(24,80))
            print("PTY",sig,file=sys.stderr,flush=True)
            old=termios.tcgetattr(slave)
            p=subprocess.Popen([sys.executable,'-B','-m','orchestrator','tui'],
                               stdin=slave,stdout=slave,stderr=slave)
            try:
                data=b''
                limit=time.monotonic()+10
                while b'\x1b[?1049h' not in data and time.monotonic()<limit and p.poll() is None:
                    if select.select([master],[],[],.1)[0]:
                        data+=os.read(master,65536)
                self.assertIn(b'\x1b[?1049h',data)
                time.sleep(.7)
                if sig:
                    p.send_signal(sig)
                else:
                    os.write(master,b'\x03')
                while time.monotonic()<limit and p.poll() is None:
                    if select.select([master],[],[],.1)[0]:
                        data+=os.read(master,65536)
                self.assertEqual(p.poll(),0,data[-300:])
                self.assertEqual(termios.tcgetattr(slave),old)
                self.assertIn(b'\x1b[?1049l',data)
            finally:
                if p.poll() is None:
                    p.kill()
                p.wait()
                os.close(master)
                os.close(slave)
