import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch,MagicMock
from orchestrator import mcp
from orchestrator.adapters import parse
from orchestrator.console import current_project
from orchestrator.engine import load_config,stream_updates
from orchestrator.routing import parse_models,measured_deadline,probe_routes
from orchestrator.state import State

class ReliabilityTests(unittest.TestCase):
    def test_model_list_and_deadline(self):
        self.assertEqual(parse_models('Fetching models...\ngemini-4-carbon\tGemini\nclaude-sonnet-5-5\tClaude\nunknown\n'),['gemini-4-carbon','claude-sonnet-5-5'])
        now=time.time(); self.assertEqual(measured_deadline({'weekly':{'remaining':0,'reset':now+10},'5h':{'remaining':0,'reset':now+20}},now,100),now+20)
    def test_compaction_diagnostics_only(self):
        self.assertEqual(parse('codex',[json.dumps({'type':'turn.failed','error':'error running remote compact task'})],'',1).kind,'compaction')
        self.assertEqual(parse('codex',[json.dumps({'type':'item.completed','item':{'type':'command_execution','aggregated_output':'context_length_exceeded'}})],'',1).kind,'error')
    def test_progress_extraction_without_display(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'stream'; p.write_text(json.dumps({'type':'thread.started','thread_id':'12345678-1234-1234-1234-123456789abc'})+'\n'+json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'progress'}})+'\n'); progress={}
            offset,pending=stream_updates(p,'codex',0,b'',False,progress); self.assertEqual(progress['response'],'progress'); self.assertEqual(offset,p.stat().st_size); self.assertEqual(pending,b'')
    def test_project_alias(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td); repo=p/'repo'; repo.mkdir(); subprocess.run(['git','init','-q',str(repo)],check=True); alias=p/'alias'; alias.symlink_to(repo,target_is_directory=True)
            state=State(p/'runtime')
            try: self.assertEqual(current_project(state,repo)['id'],current_project(state,alias)['id']); self.assertEqual(state.one('SELECT count(*) FROM projects')[0],1)
            finally: state.close()
    def test_incompatible_schema(self):
        with tempfile.TemporaryDirectory() as td:
            state=State(Path(td))
            state.write('PRAGMA user_version=2')
            state.close()
            with self.assertRaises(RuntimeError): State(Path(td))
