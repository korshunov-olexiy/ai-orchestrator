"""Short SQLite transactions. The worktree flock fences the owner, including its children."""
import time

DEFERRED=75


def schedule(db,tid,cfg,wait,priority=0,dependency=None,manual=False):
    now=time.time()
    db.execute('INSERT INTO budgets(task,created,launch_limit,manual) VALUES(?,?,?,?)',
               (tid,now,cfg['max_attempts'],int(bool(manual))))
    if manual:
        from .failover import manual as record
        record(db,tid,'manual_handoff' if manual=='handoff' else 'manual_resume')
    db.execute("""INSERT OR REPLACE INTO schedule(task,priority,scheduled_at,attempt_limit,timeout,deadline,dependency)
       VALUES(?,?,?,?,?,?,?)""",(tid,priority,now,cfg['max_attempts'],cfg['timeout_seconds'],now+wait,dependency))


def defer(state,tid,until,kind):
    with state.db:
        row=state.one('SELECT * FROM schedule WHERE task=?',(tid,))
        if not row: return None
        if until>row['deadline'] or row['retries']>=row['attempt_limit']:
            if kind=='retry_wait':
                state.db.execute("UPDATE tasks SET status='failed',reason='retry limit' WHERE id=?",(tid,))
            return 2
        state.db.execute("UPDATE workflows SET state=?,updated=? WHERE id=(SELECT workflow FROM steps WHERE task=?)",
                         (kind,time.time(),tid))
        state.db.execute('UPDATE schedule SET next_retry_at=?,retries=retries+1 WHERE task=?',(until,tid))
        state.db.execute('UPDATE tasks SET status=?,updated=?,reason=? WHERE id=?',(kind,time.time(),'scheduled',tid))
    return DEFERRED


def take(state,pid):
    db=state.db
    now=time.time()
    with db:
        db.execute('BEGIN IMMEDIATE')
        stop=state.one('SELECT stop FROM runtime_state WHERE project_id=?',(pid,))[0]
        if not stop and not state.interrupted and not state.one(
                "SELECT 1 FROM tasks WHERE project_id=? AND status IN ('interrupted','uncertain')",(pid,)):
            task=state.one("""SELECT t.* FROM tasks t LEFT JOIN schedule s ON t.id=s.task
                WHERE t.project_id=? AND t.status IN ('queued','paused_quota','retry_wait') AND t.result IS NULL
                AND coalesce(s.next_retry_at,0)<=?
                AND (s.dependency IS NULL OR EXISTS(SELECT 1 FROM tasks dep WHERE dep.id=s.dependency AND dep.status='done'))
                AND NOT EXISTS(SELECT 1 FROM tasks x WHERE x.conversation_id=t.conversation_id AND x.id<t.id
                  AND x.status IN ('queued','paused_quota','retry_wait','running') AND x.result IS NULL)
                ORDER BY EXISTS(SELECT 1 FROM steps WHERE task=t.id AND role IN ('review','final_verify')) DESC,s.priority DESC,t.id LIMIT 1""",(pid,now))
            if task:
                db.execute("UPDATE tasks SET status='running',reason='runtime',updated=? WHERE id=?",(now,task['id']))
                db.execute("UPDATE workflows SET state='running' WHERE id=(SELECT workflow FROM steps WHERE task=?)",(task['id'],))
                return task,0
            soon=state.one("""SELECT min(next_retry_at) FROM schedule JOIN tasks ON tasks.id=schedule.task
                WHERE project_id=? AND status IN ('paused_quota','retry_wait','queued') AND result IS NULL
                AND next_retry_at>?""",(pid,now))[0]
            if state.one("""SELECT 1 FROM steps JOIN workflows ON workflows.id=steps.workflow
                WHERE workflows.project_id=? AND workflows.state='running' AND steps.state='pending'""",(pid,)):
                return None,.1
            if soon: return None,min(2,max(.1,soon-now))
        db.execute('DELETE FROM runtime_state WHERE project_id=?',(pid,))
        return None,0
