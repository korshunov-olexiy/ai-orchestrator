"""Offline diagnosis of retained endurance fixtures, independent of runtime HOME."""
import contextlib
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from orchestrator import runtime, scheduler
from orchestrator.console import current_project
from orchestrator.engine import load_config
from orchestrator.state import State
from scripts import inspect_endurance, persistent


class EnduranceDiagnostics(unittest.TestCase):
    def test_clocks_distinguish_suspend_and_wall_adjustment(self):
        fields=persistent.clock_fields((100,1000,200),(110,1320,510))
        self.assertEqual(fields['elapsed'],10)
        self.assertEqual(fields['suspend_estimate'],300)
        self.assertEqual(fields['wall_minus_boottime'],10)
        fields=persistent.clock_fields((100,1000,None),(110,950,None))
        self.assertEqual(fields['wall_minus_monotonic'],-60)
        self.assertIsNone(fields['suspend_estimate'])

    def test_retained_old_fixture_reconstructs_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); repo=root/'project'
            subprocess.run(['git','init','-q',repo],check=True)
            with contextlib.closing(State(root)) as state:
                project=current_project(state,repo)['id']; cfg=load_config(root)
                anchor=state.create(project,'idle deadline')
                with patch.object(runtime,'start'),patch.object(runtime,'say'):
                    runtime.submit(state,anchor,cfg,['agy'],True,True,180,detach=True)
                # Reproduce the beta.3 design with a forward wall clock jump.
                deadline=state.one('SELECT scheduled_at FROM schedule WHERE task=?',(anchor,))[0]+3900
                state.write('UPDATE schedule SET next_retry_at=? WHERE task=?',(deadline,anchor))
                state.write('INSERT INTO runtime_state VALUES(?,?,?,0,?)',(project,1,'fixture',deadline))
                state.interrupted=False
                with patch.object(scheduler.time,'time',return_value=deadline+1):
                    task,_=scheduler.take(state,project)
                self.assertEqual(task['id'],anchor)
                state.write("UPDATE tasks SET status='done',result=0 WHERE id=?",(anchor,))
                with self.assertRaisesRegex(ValueError,'Завдання не активне'):
                    runtime.control(state,anchor,'stop')
                path=state.data/'runtime.db'
                before=hashlib.sha256(path.read_bytes()).hexdigest()
                data=inspect_endurance.inspect(root)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),before)
                self.assertEqual(data['anchor']['status'],'done')
                self.assertEqual(data['anchor']['next_retry_at'],deadline)
                self.assertTrue(any('queued → running' in r['detail'] for r in data['anchor']['transitions']))
                self.assertEqual(data['integrity_check'],['ok'])
                self.assertEqual(data['foreign_key_violations'],0)

    def test_missing_fixture_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with self.assertRaises(ValueError): inspect_endurance.inspect(root)
            self.assertFalse((root/'state-v6').exists())

    def test_unrelated_database_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with contextlib.closing(State(root)):
                with self.assertRaisesRegex(ValueError,'Not a recognized'):
                    inspect_endurance.inspect(root)
