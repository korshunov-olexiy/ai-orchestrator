import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch,Mock
from orchestrator.mcp_server import Tools
from orchestrator.processes import terminate
from orchestrator.state import State
from orchestrator.tools import read


class Boundaries(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.repo=self.root/'repo'
        self.repo.mkdir()

    def test_changed_root(self):
        server=Tools(self.repo,profile='inspect')
        self.addCleanup(server.close)
        self.repo.rename(self.root/'old')
        self.repo.mkdir()
        self.assertTrue(server.call('project_info',{})['isError'])

    def test_links(self):
        file=self.root/'private'
        file.write_text('hidden')
        (self.repo/'alias').write_text('hidden')
        with patch('orchestrator.tools.os.fstat',return_value=Mock(st_nlink=2)):
            with self.assertRaises(ValueError): read(self.repo,'alias',0)
        (self.repo/'state-v6').symlink_to(self.root)
        with self.assertRaises(ValueError): State(self.repo)

    def test_pid_reuse(self):
        child=Mock(pid=123,birth='10')
        with patch('orchestrator.processes.identity',return_value='11'),patch('os.killpg') as kill:
            terminate(child)
            kill.assert_not_called()

    def test_wal_symlink(self):
        home=self.repo/'state-v6'
        home.mkdir()
        (home/'runtime.db-wal').symlink_to(self.root/'absent')
        with self.assertRaises(ValueError): State(self.repo)

    def test_static_guard(self):
        from orchestrator.mcp import managed
        from orchestrator.engine import load_config
        cfg=load_config(self.root)
        cfg['bridge']['auto_start']=False
        with patch('orchestrator.mcp.port_busy',return_value=True):
            with self.assertRaises(RuntimeError),managed(self.root,cfg,self.repo,agent='agy'): pass
            cfg['agents']['agy']['command']=['custom']
            with managed(self.root,cfg,self.repo,agent='agy') as env: self.assertEqual(env,{})
            cfg['bridge']['auto_start']=True
            with self.assertRaises(RuntimeError),managed(self.root,cfg,self.repo,agent='agy'): pass
