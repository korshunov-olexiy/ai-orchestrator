import subprocess
import sys
import unittest
from unittest.mock import patch

from orchestrator.cli import main
from orchestrator.engine import load_config
from orchestrator.state import root_path
from orchestrator.tui import launch


class Entry(unittest.TestCase):
    def test_classic(self):
        with patch('orchestrator.cli.interactive',return_value=0) as classic:
            main([])
            main(['--classic'])
            self.assertEqual(classic.call_count,2)

    def test_no_site(self):
        code = """import sys
from unittest.mock import patch
from orchestrator.cli import main
with patch('sys.stdin.isatty',return_value=True),patch('sys.stdout.isatty',return_value=True):
    assert main(['tui'])==2
assert 'textual' not in sys.modules
"""
        p=subprocess.run([sys.executable,'-B','-S','-c',code],capture_output=True)
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn(b'--classic',p.stderr)

    def test_plain(self):
        cfg=load_config(root_path())
        cfg['ui']['mode']='plain'
        with patch('sys.stdin.isatty',return_value=True),patch('sys.stdout.isatty',return_value=True):
            self.assertEqual(launch(root_path(),cfg),2)
