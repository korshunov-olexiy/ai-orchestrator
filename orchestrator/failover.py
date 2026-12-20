"""Local receipts. Only engine-owned lifecycle events can advance a transition."""
import dataclasses
import hashlib
import json
import secrets
import time

SCHEMA="""
CREATE TABLE IF NOT EXISTS native_operations(
 run INTEGER REFERENCES runs, call_id TEXT, argument_digest TEXT, effects TEXT, PRIMARY KEY(run,call_id));
CREATE TABLE IF NOT EXISTS unknown_trials(budget INTEGER PRIMARY KEY REFERENCES budgets, run INTEGER REFERENCES runs);
CREATE TABLE IF NOT EXISTS failover_transitions(
 id INTEGER PRIMARY KEY, task INTEGER NOT NULL REFERENCES tasks, budget INTEGER REFERENCES budgets,
 source INTEGER REFERENCES runs, destination INTEGER UNIQUE REFERENCES runs,
 trigger TEXT, mode TEXT, diagnostic TEXT, requested_at REAL, checkpoint_at REAL,
 checkpoint TEXT, manifest TEXT, handoff_digest TEXT, ack_hash TEXT, ack INTEGER DEFAULT 0,
 destination_started_at REAL,destination_finished_at REAL,status TEXT,reason TEXT,next_probe_at REAL);
CREATE INDEX IF NOT EXISTS transition_task ON failover_transitions(task,id);
CREATE VIEW IF NOT EXISTS failover_history AS
 SELECT f.*,t.project_id,t.conversation_id,s.workflow,s.id step,
 a.agent source_provider,a.model source_model,b.agent destination_provider,b.model destination_model,
 b.status destination_result
 FROM failover_transitions f JOIN tasks t ON t.id=f.task JOIN runs a ON a.id=f.source
 LEFT JOIN steps s ON s.task=t.id LEFT JOIN runs b ON b.id=f.destination;
CREATE TRIGGER IF NOT EXISTS interrupted_transfer AFTER UPDATE OF status ON runs
 WHEN new.status='interrupted' BEGIN
 UPDATE failover_transitions SET status='uncertain',reason='interrupted',destination_finished_at=new.finished
 WHERE destination=new.id;
END;
"""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def standard(spec,agent):
    return spec['command']==[agent] and not spec.get('env') and not spec.get('extra_args')


def pending(state,tid):
    return state.one("""SELECT * FROM failover_transitions WHERE task=? AND destination IS NULL
        AND status IN ('checkpoint_saved','deferred') ORDER BY id DESC LIMIT 1""",(tid,))


def stop(state,tid,reason,status='blocked_by_safety',until=None):
    state.write("""UPDATE failover_transitions SET status=?,reason=?,next_probe_at=? WHERE task=?
        AND destination IS NULL AND status IN ('checkpoint_saved','deferred')""",(status,reason,until,tid))


def manual(db,tid,mode):
    db.execute("""UPDATE failover_transitions SET status='failed',reason='manual intervention'
        WHERE task=? AND destination IS NULL AND status IN ('checkpoint_saved','deferred')""",(tid,))
    db.execute("""INSERT INTO failover_transitions(task,budget,source,trigger,mode,requested_at,
      checkpoint_at,checkpoint,status,reason)
      SELECT ?, (SELECT max(id) FROM budgets WHERE task=?), r.id,r.status,?,?,c.created,
      json_extract(c.snapshot,'$.fingerprint'),'checkpoint_saved',? FROM runs r
      LEFT JOIN checkpoints c ON c.run_id=r.id AND c.phase='after'
      WHERE r.task_id=? ORDER BY r.id DESC LIMIT 1""",(tid,tid,mode,time.time(),mode,tid))


def prepare(state,row,task,snap,manifest,prompt):
    jobs=[dict(j) for j in state.all("""SELECT id,state,exit_code FROM jobs WHERE task_id=?
            ORDER BY rowid DESC LIMIT 51""",(task['id'],))]
    unresolved=[e[0] for e in state.all("""SELECT e.id FROM evidence e JOIN runs r ON r.id=e.run_id
        WHERE r.task_id=? AND resolution IN ('unknown_outcome','unresolved') ORDER BY e.id DESC LIMIT 51""",(task['id'],))]
    if len(jobs)>50 or len(unresolved)>50: manifest['omitted'].append('older operations')
    effects=[dict(row) for row in state.all("""SELECT e.id,e.result,e.exit_code,n.effects FROM evidence e
        JOIN native_operations n ON n.run=e.run_id AND n.call_id=e.call_id
        WHERE e.run_id=? ORDER BY e.id DESC LIMIT 10""",(row['source'],))]
    manifest.update(native=effects,task=task['id'],requirement=digest(task['prompt']),source=row['source'],
        checkpoint=row['checkpoint'],files=snap['files'],continuous=row['checkpoint']==snap['fingerprint'],
        jobs=jobs[:50],unresolved=unresolved[:50])
    ack='HANDOFF_ACK: '+secrets.token_hex(12)
    prompt+='\nПеред підсумковим статусом поверни окремим рядком '+ack+'\n'
    prompt+='Не повторюй завершених операцій. Перевір незавершені дії та зовнішні наслідки.\n'
    prompt+=json.dumps(dict(jobs=jobs[:10],unresolved=unresolved[:10],native_effects=effects))+'\n'
    manifest['approx_tokens']=(len(prompt)+2)//3
    return prompt,digest(ack)


def select(db,row,run,manifest,prompt,ack_hash,destination_provenance):
    db.execute("""UPDATE failover_transitions SET destination=?,status='destination_selected',
        mode=CASE WHEN mode LIKE 'automatic_%' AND ? THEN 'synthetic_test' ELSE mode END,
        manifest=?,handoff_digest=?,ack_hash=?,next_probe_at=NULL,reason='selected' WHERE id=?""",
        (run,destination_provenance['origin']=='integration_mock',json.dumps(manifest,ensure_ascii=False),digest(prompt),ack_hash,row['id']))


def finish(state,tid,bid,run,outcome,trigger,status,after,blocked,execution_provenance):
    db=state.db
    now=time.time()
    incoming=state.one('SELECT * FROM failover_transitions WHERE destination=?',(run,))
    if incoming:
        ack=any(digest(line.strip())==incoming['ack_hash'] for line in outcome.response.splitlines())
        end='uncertain' if blocked else 'destination_completed' if status=='done' and incoming['destination_started_at'] else 'failed'
        db.execute("""UPDATE failover_transitions SET destination_finished_at=?,status=?,reason=?,ack=?
            WHERE destination=?""",(now,end,status,ack,run))
    if trigger not in ('quota','rate_limit','model_unavailable'): return
    diagnostic=dataclasses.asdict(outcome.diagnostic) if outcome.diagnostic else {}
    from . import __version__
    diagnostic['version']=__version__
    diagnostic['run']=run
    diagnostic['error_digest']=digest(outcome.error)
    db.execute("""INSERT INTO failover_transitions(task,budget,source,trigger,mode,diagnostic,requested_at,
        checkpoint_at,checkpoint,status,reason) VALUES(?,?,?,?,?,?,?,
        (SELECT created FROM checkpoints WHERE run_id=? AND phase='after'),?,?,?)""",
        (tid,bid,run,trigger,'synthetic_test' if execution_provenance['origin']=='integration_mock' else 'automatic_'+trigger,json.dumps(diagnostic),
         now,run,after.get('fingerprint'),'blocked_by_safety' if blocked else 'checkpoint_saved',blocked or trigger))


def doctor(state,cfg,cwd):
    import os
    import re
    import shutil
    import subprocess
    from pathlib import Path
    from . import mcp,adapters
    from .gitstate import snapshot
    cwd=Path(cwd)
    root=state.root
    try:
        git='blocked' if snapshot(cwd)['incomplete'] else 'ready'
    except (RuntimeError,OSError,subprocess.SubprocessError): git='blocked'
    private=all(not p.is_symlink() and not p.stat().st_mode & 0o077 for p in
        (root,state.data,state.data/'runtime.db',root/'config.json',root/'mcp-v4.json') if p.exists())
    free=shutil.disk_usage(root).free
    report=dict(worktree=git,private='ready' if private else 'blocked',free_bytes=free,
        sqlite=state.one('PRAGMA journal_mode')[0],memory='ready' if state.one(
        'SELECT count(*) FROM memory_fts WHERE memory_fts MATCH "diagnostic"') else 'unknown',
        order=cfg['order'],cooldowns=[dict(r) for r in state.all(
        'SELECT * FROM quota_state WHERE blocked_until>?',(time.time(),))],
        probes=[dict(r) for r in state.all('SELECT * FROM quota_windows ORDER BY id DESC LIMIT 8')])
    for probe in report['probes']:
        if probe['probe_status']=='success':
            from .routing import quota_status
            probe['current_status']=quota_status(dict(remaining=probe['remaining'],reset=probe['observed_reset']),
                probe['observed_at'],probe['expires_at']-probe['observed_at'],time.time())
        else: probe['current_status']='unknown'
    enabled=cfg['bridge']['auto_start']
    occupied=mcp.port_busy()
    from .provenance import BUILD,observe
    from . import __version__
    lease=mcp.busy()
    report.update(installation=str(root),version=__version__,build=BUILD,require_mcp=cfg['require_mcp'],
        registration_lease='busy' if lease else 'free',static_port_busy=occupied)
    try:
        conflict=mcp.NAME in mcp.servers(mcp.read_json(mcp.project_config(cwd)))
        data=mcp.settings(root)
        token=data.get('token')
        registered=bool(token and data.get('configured') and private and
            mcp.valid_agy(mcp.servers(mcp.read_json(mcp.agy_config())).get(mcp.NAME),token)
            and standard(cfg['agents']['codex'],'codex') and mcp.codex_entry(cfg['agents']['codex'],cwd,token))
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
        conflict=True
        registered=False
    report.update(registration='busy' if lease else 'blocked' if occupied or conflict or not registered else 'ready',
                  linked=(root/'mcp-owner.json').exists(),project_conflict=conflict)
    for agent,spec in cfg['agents'].items():
        native=standard(spec,agent)
        version=None
        if native and shutil.which(agent):
            try:
                proc=mcp.cli_call(spec,['--version'],cwd)
                match=re.search(r'\b\d+\.\d+\.\d+\b',proc.stdout+proc.stderr)
                if not proc.returncode and match: version=match[0]
            except (OSError,subprocess.SubprocessError): pass
        default='.codex' if agent=='codex' else '.gemini/antigravity-cli'
        home=Path(os.path.expandvars(cfg.get('history',{}).get(agent+'_home',
            os.getenv(agent.upper()+'_HOME',str(Path.home()/default))))).expanduser()
        bridge=enabled and not conflict and (agent=='codex' and native or registered and not occupied)
        origin=observe(agent,spec,cwd,native,root)['origin']
        report[agent]=dict(origin=origin,cli=('ready' if version else 'blocked') if native else 'unknown',
            version=version,history='ready' if os.access(home,os.R_OK|os.X_OK) else 'unknown',
            capabilities=adapters.capabilities(agent,spec),mcp='busy' if agent=='agy' and lease else 'ready' if bridge else 'blocked')
    report['status']='blocked' if (not private or git!='ready' or free<1048576 or
        any(report[a]['cli']=='blocked' or cfg.get('require_mcp') and report[a]['mcp']=='blocked'
        for a in cfg['order'])) else 'warning' if (report['cooldowns'] or any(report[a]['origin']!='local_cli' for a in cfg['order']) or any(
            report[a][k]!='ready' for a in cfg['order'] for k in ('history','mcp','cli'))) else 'ready'
    if lease and report['status']!='blocked': report['status']='busy'
    return report
