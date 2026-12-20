"""Small, rollback-compatible indexes and quiet-boundary SQLite cache release."""
import sqlite3
import time

# The predicates intentionally match the existing SQL. No row/trigger changes.
INDEXES = {
    'perf_tasks_done': "CREATE INDEX IF NOT EXISTS perf_tasks_done ON tasks(status) WHERE status='done'",
    'perf_active_conversation': """CREATE INDEX IF NOT EXISTS perf_active_conversation
        ON tasks(conversation_id,id) WHERE status IN ('queued','paused_quota','retry_wait','running') AND result IS NULL""",
    'perf_checkpoints_task': 'CREATE INDEX IF NOT EXISTS perf_checkpoints_task ON checkpoints(task_id,id)',
    'perf_memory_history': """CREATE INDEX IF NOT EXISTS perf_memory_history
        ON memory_items(project_id,source) WHERE active=1 AND trust='history'""",
    'perf_runs_logs': """CREATE INDEX IF NOT EXISTS perf_runs_logs
        ON runs(id) WHERE finished IS NOT NULL AND log_dir<>''""",
    'perf_unfinished': 'CREATE INDEX IF NOT EXISTS perf_unfinished ON tasks(project_id,id) WHERE result IS NULL',
}


def ensure_indexes(db):
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'perf_%'")}
    missing = INDEXES.keys() - names
    if missing:
        with db:
            db.execute('BEGIN IMMEDIATE')
            for name in sorted(missing):
                db.execute(INDEXES[name])


class IdleCache:
    """Release unused SQLite connection memory once per sustained idle interval.

    No GC, allocator manipulation, file deletion, VACUUM, checkpoint or restart.
    Call only after scheduler returns no task, outside its transaction.
    """
    def __init__(self, seconds=30):
        self.seconds = seconds
        self.since = None
        self.released = False
        self.releases = 0
        self.errors = 0

    def active(self):
        self.since = None
        self.released = False

    def idle(self, db, now=None):
        now = time.monotonic() if now is None else now
        if self.since is None:
            self.since = now
        if self.released or now - self.since < self.seconds or db.in_transaction:
            return False
        self.released = True
        try:
            db.execute('PRAGMA shrink_memory').close()
        except sqlite3.Error:
            # Optional optimization; ordinary scheduler transactions remain
            # authoritative and surface actual database failures.
            self.errors += 1
            return False
        self.releases += 1
        return True
