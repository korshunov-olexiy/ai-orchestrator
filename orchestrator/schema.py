"""Version 6 only. SQLite enforces transitions even if a worker dies mid-update."""
TRANSITIONS = {
    'pending':'queued running cancelled paused paused_quota',
    'queued':'running paused paused_quota cancelled interrupted failed uncertain',
    'running':'done needs_review failed interrupted uncertain paused_quota retry_wait handoff cancelled paused',
    'retry_wait':'running interrupted uncertain paused cancelled failed paused_quota',
    'handoff':'running interrupted uncertain paused cancelled failed paused_quota',
    'paused_quota':'queued running interrupted uncertain cancelled paused failed',
    'interrupted':'queued running cancelled',
    'uncertain':'queued running cancelled',
    'paused':'queued running cancelled',
    'failed':'queued running cancelled',
    'needs_review':'queued running cancelled',
    'done':'',
    'cancelled':'',
}
KINDS = ('requirement','decision','environment','known_issue','test_result','task_progress',
         'user_preference','next_action','artifact','architecture','constraint')
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY,name TEXT UNIQUE NOT NULL,path TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY,project_id INTEGER NOT NULL REFERENCES projects,created REAL NOT NULL, UNIQUE(id,project_id));
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,conversation_id INTEGER NOT NULL REFERENCES conversations,
 role TEXT CHECK(role IN ('user','assistant','review')),body TEXT NOT NULL,created REAL NOT NULL, UNIQUE(id,conversation_id));
CREATE INDEX IF NOT EXISTS conversation_messages ON messages(conversation_id,id);
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY,project_id INTEGER NOT NULL,conversation_id INTEGER NOT NULL,
 message_id INTEGER UNIQUE NOT NULL,request_id TEXT UNIQUE NOT NULL,status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN {tuple(TRANSITIONS)}),
 created REAL NOT NULL,updated REAL NOT NULL, options TEXT, control TEXT, reason TEXT DEFAULT '', result INTEGER,
 FOREIGN KEY(conversation_id,project_id) REFERENCES conversations(id,project_id),
 FOREIGN KEY(message_id,conversation_id) REFERENCES messages(id,conversation_id));
CREATE VIEW IF NOT EXISTS task_text AS SELECT t.*,m.body AS prompt FROM tasks t JOIN messages m ON m.id=t.message_id;
CREATE INDEX IF NOT EXISTS tasks_project ON tasks(project_id,status,id);
CREATE UNIQUE INDEX IF NOT EXISTS one_writer ON tasks(project_id) WHERE status='running';
CREATE TABLE IF NOT EXISTS native_sessions(id INTEGER PRIMARY KEY,conversation_id INTEGER NOT NULL REFERENCES conversations,
 agent TEXT NOT NULL,generation INTEGER NOT NULL,session_id TEXT NOT NULL,active INTEGER DEFAULT 1,synced REAL DEFAULT 0,
 UNIQUE(agent,session_id), UNIQUE(conversation_id,agent,generation));
CREATE UNIQUE INDEX IF NOT EXISTS active_session ON native_sessions(conversation_id,agent) WHERE active=1;
CREATE VIEW IF NOT EXISTS sessions AS SELECT t.id task_id,s.agent,s.session_id,s.synced,s.id FROM tasks t JOIN native_sessions s USING(conversation_id) WHERE s.active=1;
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY,task_id INTEGER NOT NULL REFERENCES tasks,agent TEXT NOT NULL,
 status TEXT NOT NULL,started REAL NOT NULL,finished REAL,native_id INTEGER REFERENCES native_sessions,returncode INTEGER,
 response TEXT DEFAULT '',error TEXT DEFAULT '',evidence TEXT DEFAULT '',log_dir TEXT NOT NULL DEFAULT '',pid INTEGER,
 full_access INTEGER NOT NULL DEFAULT 0,model TEXT DEFAULT '',quota_family TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS runs_task ON runs(task_id,id);
CREATE INDEX IF NOT EXISTS route_history ON runs(agent,model,id);
CREATE TABLE IF NOT EXISTS checkpoints(id INTEGER PRIMARY KEY,task_id INTEGER NOT NULL REFERENCES tasks,run_id INTEGER REFERENCES runs,phase TEXT NOT NULL,created REAL NOT NULL,snapshot TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quota_state(agent TEXT PRIMARY KEY,blocked_until REAL NOT NULL,reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quota_observations(id INTEGER PRIMARY KEY,route TEXT,window TEXT,remaining REAL,reset REAL,observed REAL,ttl INTEGER,source TEXT,status TEXT);
CREATE INDEX IF NOT EXISTS observations ON quota_observations(route,window,id);
CREATE TABLE IF NOT EXISTS native_history(project_id INTEGER NOT NULL REFERENCES projects,agent TEXT NOT NULL,session_id TEXT NOT NULL,source_path TEXT NOT NULL,modified REAL NOT NULL,messages TEXT NOT NULL,warnings INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(project_id,agent,session_id));
CREATE TABLE IF NOT EXISTS task_history(task_id INTEGER NOT NULL REFERENCES tasks,agent TEXT NOT NULL,session_id TEXT NOT NULL,PRIMARY KEY(task_id,agent,session_id));
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,task_id INTEGER REFERENCES tasks,run_id INTEGER REFERENCES runs,created REAL,kind TEXT,detail TEXT);
CREATE INDEX IF NOT EXISTS event_cursor ON events(task_id,id);
CREATE TABLE IF NOT EXISTS processes(run_id INTEGER PRIMARY KEY REFERENCES runs,start_time TEXT);
CREATE TABLE IF NOT EXISTS runtime_state(project_id INTEGER PRIMARY KEY REFERENCES projects,pid INTEGER,identity TEXT,stop INTEGER DEFAULT 0,heartbeat REAL);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,project_id INTEGER NOT NULL REFERENCES projects,task_id INTEGER REFERENCES tasks,run_id INTEGER REFERENCES runs,
 command TEXT,started REAL,state TEXT,pid INTEGER,identity TEXT,timeout INTEGER,exit_code INTEGER,stdout TEXT DEFAULT '',stderr TEXT DEFAULT '',finished REAL,reason TEXT);
CREATE INDEX IF NOT EXISTS job_project ON jobs(project_id,started);
CREATE TABLE IF NOT EXISTS tool_calls(id INTEGER PRIMARY KEY,run_id INTEGER REFERENCES runs,tool TEXT,created REAL,detail TEXT);
CREATE TABLE IF NOT EXISTS memory_items(id INTEGER PRIMARY KEY,project_id INTEGER NOT NULL REFERENCES projects,conversation_id INTEGER REFERENCES conversations,
 kind TEXT NOT NULL CHECK(kind IN {KINDS}),body TEXT,message_id INTEGER UNIQUE REFERENCES messages,source TEXT NOT NULL,
 created REAL NOT NULL,priority INTEGER DEFAULT 5,active INTEGER DEFAULT 1 CHECK(active IN (0,1)),trust TEXT NOT NULL,
 event_id INTEGER REFERENCES events,replaces INTEGER REFERENCES memory_items,CHECK((body IS NULL)<>(message_id IS NULL)));
CREATE INDEX IF NOT EXISTS memory_project ON memory_items(project_id,active,kind,priority);
CREATE VIEW IF NOT EXISTS memory AS SELECT i.*,coalesce(i.body,m.body) content FROM memory_items i LEFT JOIN messages m ON m.id=i.message_id;
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(content);
CREATE TRIGGER IF NOT EXISTS index_insert AFTER INSERT ON memory_items WHEN new.active=1 BEGIN
 INSERT INTO memory_fts(rowid,content) SELECT id,content FROM memory WHERE id=new.id;
END;
CREATE TRIGGER IF NOT EXISTS index_update AFTER UPDATE ON memory_items BEGIN
 DELETE FROM memory_fts WHERE rowid=old.id;
 INSERT INTO memory_fts(rowid,content) SELECT id,content FROM memory WHERE id=new.id AND active=1;
END;
CREATE TRIGGER IF NOT EXISTS index_delete AFTER DELETE ON memory_items BEGIN DELETE FROM memory_fts WHERE rowid=old.id; END;
CREATE TABLE IF NOT EXISTS transitions(src TEXT,dst TEXT,PRIMARY KEY(src,dst));
CREATE TRIGGER IF NOT EXISTS transition AFTER UPDATE OF status ON tasks WHEN old.status<>new.status BEGIN
 SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM transitions WHERE src=old.status AND dst=new.status) THEN RAISE(ABORT,'Недопустимий перехід') END;
 INSERT INTO events(task_id,created,kind,detail) VALUES(new.id,new.updated,'transition',old.status||' → '||new.status||' '||new.reason);
END;
"""

HOTFIX = """
CREATE TABLE IF NOT EXISTS job_logs(
 job_id TEXT PRIMARY KEY REFERENCES jobs, cwd TEXT NOT NULL, scope TEXT NOT NULL,
 stdout_path TEXT NOT NULL,stderr_path TEXT NOT NULL, complete INTEGER DEFAULT 0,
 truncated INTEGER DEFAULT 0, error TEXT, bytes INTEGER DEFAULT 0,expired INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS evidence(
 id INTEGER PRIMARY KEY,run_id INTEGER REFERENCES runs,call_id TEXT,agent TEXT,tool TEXT,
 started REAL,finished REAL,result TEXT,exit_code INTEGER,category TEXT,resolution TEXT,
 log TEXT,retry_id INTEGER REFERENCES evidence,UNIQUE(run_id,call_id));
CREATE INDEX IF NOT EXISTS unresolved ON evidence(run_id,resolution);
"""

PIPELINE = """
CREATE TABLE IF NOT EXISTS profiles(project_id INTEGER PRIMARY KEY REFERENCES projects,digest TEXT NOT NULL,spec TEXT NOT NULL,source TEXT NOT NULL,trusted REAL);
CREATE TABLE IF NOT EXISTS workflows(id INTEGER PRIMARY KEY,project_id INTEGER REFERENCES projects,mode TEXT,state TEXT,
 goal TEXT,profile TEXT,revisions INTEGER DEFAULT 0,max_revisions INTEGER,created REAL,updated REAL,report TEXT);
CREATE TABLE IF NOT EXISTS steps(id INTEGER PRIMARY KEY,workflow INTEGER REFERENCES workflows,role TEXT,state TEXT,
 task INTEGER UNIQUE REFERENCES tasks,prior INTEGER REFERENCES steps,detail TEXT,created REAL,finished REAL,attempts INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS workflow_steps ON steps(workflow,id);
CREATE TABLE IF NOT EXISTS checks(id INTEGER PRIMARY KEY,project INTEGER REFERENCES projects,step INTEGER REFERENCES steps,
 name TEXT,profile TEXT,fingerprint TEXT,job TEXT REFERENCES jobs,status TEXT,created REAL);
CREATE INDEX IF NOT EXISTS reusable ON checks(project,profile,fingerprint,name);
CREATE TABLE IF NOT EXISTS artifacts(id INTEGER PRIMARY KEY,step INTEGER REFERENCES steps,path TEXT,digest TEXT,size INTEGER,created REAL);
CREATE TABLE IF NOT EXISTS schedule(task INTEGER PRIMARY KEY REFERENCES tasks,priority INTEGER DEFAULT 0,scheduled_at REAL,
 next_retry_at REAL DEFAULT 0,retries INTEGER DEFAULT 0,attempt_limit INTEGER,timeout INTEGER,deadline REAL,dependency INTEGER REFERENCES tasks);
CREATE INDEX IF NOT EXISTS ready_tasks ON schedule(next_retry_at,priority);
INSERT OR IGNORE INTO transitions VALUES('retry_wait','queued');
"""

KNOWLEDGE="""
CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY,project INTEGER REFERENCES projects NOT NULL,
 path TEXT NOT NULL,language TEXT,sha TEXT,size INTEGER,stamp TEXT,indexed REAL,version INTEGER,UNIQUE(project,path));
CREATE TABLE IF NOT EXISTS fragments(id INTEGER PRIMARY KEY,document INTEGER REFERENCES documents ON DELETE CASCADE,
 first_line INTEGER,last_line INTEGER,symbol TEXT);
CREATE INDEX IF NOT EXISTS document_ranges ON fragments(document,first_line);
CREATE VIRTUAL TABLE IF NOT EXISTS code_fts USING fts5(symbol,body);
CREATE TRIGGER IF NOT EXISTS drop_fragment AFTER DELETE ON fragments BEGIN
 DELETE FROM code_fts WHERE rowid=old.id;
END;
CREATE TABLE IF NOT EXISTS catalogs(project INTEGER PRIMARY KEY REFERENCES projects,updated REAL);
CREATE TABLE IF NOT EXISTS context_usage(task INTEGER PRIMARY KEY REFERENCES tasks,created REAL,budget INTEGER,estimate INTEGER,since REAL);
CREATE TABLE IF NOT EXISTS memory_labels(item INTEGER PRIMARY KEY REFERENCES memory_items ON DELETE CASCADE,category TEXT
 CHECK(category IN ('dependency','resolved_issue')));
CREATE VIEW IF NOT EXISTS tagged AS SELECT m.*,coalesce(l.category,m.kind) category FROM memory m LEFT JOIN memory_labels l ON m.id=l.item;
"""

INTEGRITY="""
CREATE TABLE IF NOT EXISTS proofs(
 job TEXT PRIMARY KEY REFERENCES jobs, input_hash TEXT NOT NULL, reusable INTEGER NOT NULL,
 log_hash TEXT NOT NULL, version INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS input_lookup ON proofs(input_hash,reusable);
CREATE TABLE IF NOT EXISTS origins(
 artifact INTEGER PRIMARY KEY REFERENCES artifacts,job TEXT NOT NULL REFERENCES jobs,input_hash TEXT NOT NULL,
 workflow INTEGER REFERENCES workflows,status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS workflow_actions(
 id INTEGER PRIMARY KEY,workflow INTEGER REFERENCES workflows,step INTEGER REFERENCES steps,
 action TEXT,reason TEXT,created REAL);
CREATE TABLE IF NOT EXISTS budgets(
 id INTEGER PRIMARY KEY,task INTEGER REFERENCES tasks,created REAL,launch_limit INTEGER,launches INTEGER DEFAULT 0,
 probes INTEGER DEFAULT 0,network INTEGER DEFAULT 0,compactions INTEGER DEFAULT 0,switches INTEGER DEFAULT 0,
 manual INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS active_budget ON budgets(task,id);
CREATE TABLE IF NOT EXISTS operation_keys(job TEXT PRIMARY KEY REFERENCES jobs,identity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evidence_jobs(item INTEGER PRIMARY KEY REFERENCES evidence,job TEXT REFERENCES jobs);
CREATE TABLE IF NOT EXISTS resolutions(item INTEGER PRIMARY KEY REFERENCES evidence,reason TEXT NOT NULL,
 source TEXT NOT NULL,created REAL NOT NULL);
INSERT OR IGNORE INTO transitions VALUES('retry_wait','queued');
"""
