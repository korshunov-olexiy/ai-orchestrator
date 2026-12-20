import tempfile
import unittest
from pathlib import Path

from orchestrator import runtime
from orchestrator.state import State


class PausedControl(unittest.TestCase):
    def test_stop_after_pause(self):
        with tempfile.TemporaryDirectory() as d:
            state=State(Path(d))
            try:
                state.write("INSERT INTO projects VALUES(1,'demo',?)",(d,))
                tid=state.create(1,'one')
                runtime.control(state,tid,'pause')
                self.assertEqual(state.task(tid)['status'],'paused')
                runtime.control(state,tid,'stop')
                self.assertEqual(state.task(tid)['status'],'cancelled')
                with self.assertRaises(ValueError):
                    runtime.control(state,tid,'pause')
                self.assertFalse(state.one('SELECT 1 FROM runs'))
            finally:
                state.close()
