"""A daemon started by a tool must not own the worktree forever."""
import json
import fcntl
import unittest
import os
from pathlib import Path
import signal
import sys
import time

import test_v060
from orchestrator.state import identity
from orchestrator.tools import Ledger
from orchestrator.mcp_server import Tools


DAEMON = """
import os,sys,subprocess
from pathlib import Path
p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(40)'],
    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
    close_fds=False,start_new_session=True)
Path('daemon').write_text(str(p.pid))
"""


class Inheritance(unittest.TestCase):
    setUp=test_v060.Supervisor.setUp
    call=test_v060.Supervisor.call

    def worklock(self):
        st=self.repo.stat()
        return Path.home()/'.cache/ai-orchestrator/worktrees'/f'{st.st_dev}-{st.st_ino}'

    def assert_free(self,lock):
        pid=int((self.repo/'daemon').read_text())
        start=identity(pid)
        try:
            self.assertTrue(start and start!='zombie')
            with lock.open('rb') as stream:
                fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        finally:
            if start and identity(pid)==start: os.kill(pid,signal.SIGTERM)

    def test_detached_agent_descendant(self):
        launcher=self.repo/'launcher.py'
        mock=self.cfg['agents']['codex']['command']
        launcher.write_text(DAEMON+f'\nos.execv(sys.executable,{mock!r}+sys.argv[1:])')
        self.cfg['agents']['codex']['command']=[sys.executable,str(launcher)]
        self.cfg['bridge']['auto_start']=False
        (self.state.root/'config.json').write_text(json.dumps(self.cfg))
        self.call('start','test','--fallback','none')
        for _ in range(100):
            if not self.state.one('SELECT 1 FROM runtime_state'): break
            time.sleep(.03)
        time.sleep(.1)
        self.assert_free(self.worklock())
        self.call('runtime','start')

    def test_detached_mcp_descendant(self):
        lock=self.repo/'owner'
        with lock.open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX)
            task=self.state.create(self.pid,'test')
            tools=Tools(self.repo,ledger=Ledger(self.state.root,self.pid,task,None,(f.fileno(),)))
            self.addCleanup(tools.close)
            result=tools.run([sys.executable,'-c',DAEMON],self.repo,5)
            self.assertEqual(result['exit_code'],0)
        self.assert_free(lock)

    def test_live_group_after_worker_loss(self):
        from orchestrator.processes import spawn
        lock=self.worklock()
        lock.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with lock.open('a+') as owner:
            fcntl.flock(owner,fcntl.LOCK_EX)
            child=spawn([sys.executable,'-c',
                         "from pathlib import Path; import time; Path('ready').touch(); time.sleep(30)"],
                        cwd=self.repo,locks=(owner.fileno(),))
            self.addCleanup(child.wait,5)
            self.addCleanup(child.terminate)
            for _ in range(100):
                if (self.repo/'ready').exists(): break
                time.sleep(.05)
            self.assertTrue((self.repo/'ready').exists())
        # Simulate the worker closing its descriptors without reaping the CLI.
        with lock.open('rb') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            self.assertIn('Група процесів',self.call('runtime','start',expected=1))
        finally:
            child.terminate()
            child.wait(5)
        self.call('runtime','start')
        self.assertEqual(lock.stat().st_size,0)

    def test_locked_queue_retries_once(self):
        lock=self.worklock()
        lock.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with lock.open('a') as owner:
            fcntl.flock(owner,fcntl.LOCK_EX)
            self.assertIn('flock',self.call('start','test','--detach',expected=1))
        self.assertEqual(self.state.task(1)['status'],'queued')
        self.assertFalse(self.state.one('SELECT 1 FROM runs'))
        self.call('runtime','start')
        self.call('attach','1')
        self.assertEqual(self.state.task(1)['status'],'done')
        self.assertEqual(self.state.one('SELECT count(*) FROM runs')[0],1)
