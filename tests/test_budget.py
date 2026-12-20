"""A scheduler wake-up never grants a new agent launch budget."""
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from orchestrator import runtime, scheduler
from orchestrator.console import current_project
from orchestrator.engine import load_config, run_task
from orchestrator.state import State


class LaunchBudget(unittest.TestCase):
    def test_quota_deferrals_survive_worker_restarts(self):
        for limit in (1, 2, 8):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                repo = root / 'project'
                subprocess.run(['git', 'init', '-q', repo], check=True)
                cfg = load_config(root)
                cfg.update(max_attempts=limit, quota_cooldown_seconds=60,
                           history={'codex_home': str(root / 'empty')})
                cfg['bridge']['auto_start'] = False
                cfg['agents']['codex'].update(
                    command=[sys.executable, str(Path(__file__).resolve().with_name('mock_agent.py')), 'codex'],
                    env={'MOCK_CODEX': 'quota'})
                with closing(State(root)) as db, patch.object(runtime, 'start'):
                    pid = current_project(db, repo)['id']
                    tid = db.create(pid, 'offline budget test')
                    runtime.submit(db, tid, cfg, ['codex'], True, True, 600, detach=True)

                for _ in range(limit + 1):
                    with closing(State(root)) as db:
                        db.interrupted = False
                        db.write('INSERT OR REPLACE INTO runtime_state VALUES(?,0,"test",0,0)', (pid,))
                        # Simulate the next deadline, without a manual resume.
                        db.write('UPDATE quota_state SET blocked_until=0')
                        db.write('UPDATE schedule SET next_retry_at=0 WHERE task=?', (tid,))
                        task, _ = scheduler.take(db, pid)
                        if not task:
                            break
                        result = run_task(db, tid, cfg, ['codex'], wait_seconds=600)
                        if result != scheduler.DEFERRED:
                            break

                with closing(State(root)) as db:
                    launches = db.one('SELECT count(*) FROM runs WHERE task_id=?', (tid,))[0]
                    self.assertEqual(launches, limit)
