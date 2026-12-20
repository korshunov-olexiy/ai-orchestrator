"""Private manual attestations. No external test is executed by this reader."""
import contextlib
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import platform
import sys
import tempfile

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
from orchestrator import __version__
from orchestrator.state import private_dir

CHECKS=('unit integration regression stress codex agy handoff natural_quota pipeline '
        'safe_codex safe_agy reboot install rollback sqlite manifest').split()
STATES='passed failed pending blocked unsupported not_applicable'.split()


def fingerprint():
    h=hashlib.sha256()
    for name in ('orchestrator','tests','scripts','config.example.json','install.sh','update.sh','test.sh'):
        p=BASE/name
        for f in sorted(p.rglob('*')) if p.is_dir() else [p]:
            if f.suffix in ('.py','.sh','.json') and '__pycache__' not in f.parts:
                h.update(str(f.relative_to(BASE)).encode()+b'\0'+hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()


def evaluate(item,version,digest):
    if (item.get('version')==version and item.get('fingerprint')==digest and item.get('date')
            and item.get('status') in STATES):
        return item['status']
    return 'pending'


from orchestrator import adapters,provenance
from orchestrator.failover import digest

REQUIRED={'automatic','quota','providers','processes','checkpoint','receipt','done',
          'same_budget','safe','build','task','logs','mcp','order','manifest'}


def inspect_transition(db,home,f):
    info=json.loads(f['diagnostic'] or '{}')
    manifest=json.loads(f['manifest'] or '{}')
    pair=db.execute("""SELECT r.*,p.observation,p.budget,p.launched,p.mcp_ready,p.prompt_hash,
        x.start_time FROM runs r JOIN execution_provenance p ON p.run=r.id
        JOIN processes x ON x.run_id=r.id WHERE r.id IN (?,?) ORDER BY r.id""",
        (f['source'],f['destination'])).fetchall()
    if len(pair)!=2: return None
    a,b=pair
    observations=[json.loads(r['observation']) for r in pair]
    task=db.execute('SELECT * FROM task_text WHERE id=?',(f['task'],)).fetchone()
    points=db.execute("""SELECT run_id,phase,snapshot,created FROM checkpoints WHERE run_id IN (?,?)
        AND phase IN ('before','after') ORDER BY id""",(a['id'],b['id'])).fetchall()
    snaps=[json.loads(p['snapshot']) for p in points]
    if len(snaps)!=4: return None
    times=[a['started'],points[0]['created'],a['launched'],a['finished'],points[1]['created'],
        f['requested_at'],b['started'],points[2]['created'],b['launched'],f['destination_started_at'],
        b['finished'],points[3]['created'],f['destination_finished_at']]
    checks=dict(
        automatic=f['mode']=='automatic_quota' and f['trigger']=='quota',
        task=a['task_id']==b['task_id']==task['id']==f['task'] and f['source']==a['id']<b['id']==f['destination'],
        build=info.get('version')==__version__ and all(o['build']==provenance.BUILD and o['version']==__version__ for o in observations),
        providers=(a['agent'],b['agent'])==('codex','agy') and all(
            o['origin']=='local_cli' and o['standard'] is True and o['controlled_test'] is False
            and o['provider']==r['agent']==o['command'] and o['cli_version'] and o['sha256']
            and Path(o['executable']).is_absolute() for r,o in zip(pair,observations)),
        order=all(type(t) in (float,int) and t>0 for t in times) and times==sorted(times),
        processes=all(r['pid'] and r['start_time'] and r['returncode'] is not None for r in pair),
        same_budget=a['budget']==b['budget']==f['budget'] and not db.execute(
            'SELECT 1 FROM budgets WHERE task=? AND id>? AND created<=?',(f['task'],f['budget'],b['started'])).fetchone(),
        mcp=all(r['mcp_ready']==1 for r in pair),
        checkpoint=all(s.get('incomplete') is False for s in snaps)
            and [(p['run_id'],p['phase']) for p in points]==[(r['id'],k) for r in pair for k in ('before','after')]
            and points[1]['created']==f['checkpoint_at'] and snaps[1]==snaps[2]
            and snaps[1]['fingerprint']==f['checkpoint']==manifest.get('checkpoint'),
        manifest=manifest.get('task')==task['id'] and manifest.get('source')==a['id']
            and manifest.get('continuous') is True and manifest.get('requirement')==digest(task['prompt'])
            and manifest.get('files')==snaps[2]['files'],
        safe=not db.execute("""SELECT 1 FROM jobs WHERE run_id IN (?,?) AND state NOT IN ('completed','failed')
            UNION ALL SELECT 1 FROM evidence WHERE run_id IN (?,?) AND resolution IN ('unresolved','unknown_outcome')
            UNION ALL SELECT 1 FROM native_operations WHERE run=?""",(a['id'],b['id'],a['id'],b['id'],a['id'])).fetchone(),
        done=f['status']=='destination_completed' and task['status']=='done' and task['result']==0
            and b['status']=='success' and b['returncode']==0,
        quota=False,receipt=False,logs=False)
    log_hashes=[]
    for r in pair:
        folder=home/'state-v6/logs'/f"run-{r['id']:08d}"
        if str(folder)!=r['log_dir'] or folder.resolve()!=folder: return None
        for name in ('prompt.txt','stdout.jsonl','stderr.log'):
            file=folder/name
            if file.is_symlink() or not file.is_file(): return None
            log_hashes.append(file_digest(file))
        if log_hashes[-3]!=r['prompt_hash']: return None
        outcome=adapters.parse_files(r['agent'],folder,r['returncode'])
        if r is a:
            checks['quota']=(outcome.kind==r['status']=='quota' and not outcome.uncertain
                and info.get('error_source') in ('terminal','event') and info.get('run')==a['id']
                and info.get('error_type')=='quota_exhausted' and info['error_digest']==digest(a['error'])==digest(outcome.error))
        else:
            prompt=(folder/'prompt.txt').read_text()
            checks['logs']=outcome.completed and outcome.kind=='success' and outcome.response==b['response']
            checks['receipt']=f['ack']==1 and task['prompt'] in prompt and any(
                line.startswith('HANDOFF_ACK: ') and digest(line.strip())==f['ack_hash'] and line.strip() in prompt
                for line in outcome.response.splitlines()) and digest(prompt[prompt.index('Виконуй лише доручення користувача.'):])==f['handoff_digest']
    return dict(schema=2,transition=f['id'],task=task['id'],source=a['id'],destination=b['id'],
        mode=f['mode'],status=f['status'],source_version=observations[0]['version'],origin=observations,
        diagnostic=info,checkpoint=f['checkpoint'],manifest=manifest,handoff=f['handoff_digest'],
        ack_hash=f['ack_hash'],times=times,logs=log_hashes,checks=checks,
        git_changed=snaps[0]!=snaps[-1],review='owner_review' if all(checks.values()) else 'incomplete')


def quota_events(home,transition=None):
    path=home/'state-v6/runtime.db'
    with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        names={r[0] for r in db.execute('SELECT name FROM sqlite_master')}
        if 'failover_history' not in names: return []
        rows=[]
        for f in db.execute("""SELECT * FROM failover_history WHERE trigger='quota' AND (? IS NULL OR id=?)
                ORDER BY id DESC LIMIT 30""",(transition,transition)):
            row=None
            try:
                if 'execution_provenance' in names: row=inspect_transition(db,home,f)
            except (TypeError,KeyError,ValueError,AttributeError,OSError,sqlite3.Error): pass
            rows.append(row or dict(transition=f['id'],task=f['task'],mode=f['mode'],status=f['status'],
                                    review='incomplete',origin='historical' if 'execution_provenance' not in names else 'unknown'))
        return rows


def attest(item,report):
    tid=item.get('attested_transition')
    if type(tid) is not int or tid<=0 or not isinstance(report,list): return False
    matches=[row for row in report if isinstance(row,dict) and row.get('transition')==tid]
    if len(matches)!=1: return False
    row=matches[0]
    checks=row.get('checks')
    if not isinstance(checks,dict) or set(checks)!=REQUIRED or not all(x is True for x in checks.values()): return False
    home=Path(item['home']).resolve(strict=True)
    if not home.is_relative_to(Path.home().resolve()) or home.stat().st_mode & 0o077: return False
    actual=quota_events(home,tid)
    if not actual or actual[0].get('review')!='owner_review': return False
    return json.dumps(row,sort_keys=True)==json.dumps(actual[0],sort_keys=True)


def file_digest(path):
    h=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(131072),b''): h.update(chunk)
    return h.hexdigest()


def sustained(path):
    """Accept only a complete, current-build schema-2 endurance trace."""
    import math
    pid=None
    last=-1
    phase='start'
    samples=0
    requested=None
    limit=None
    load_seconds=None
    last_sent=last_done=0
    def count(v): return type(v) is int and v>=0
    def number(v): return type(v) in (int,float) and math.isfinite(v) and v>=0
    try:
        with path.open() as stream:
            for line in stream:
                row=json.loads(line)
                identity=(row['pid'],row['identity'])
                if (row.get('schema')!=2 or not count(identity[0]) or not identity[0]
                        or not isinstance(identity[1],str) or not identity[1] or identity[1]=='zombie'
                        or (pid and identity!=pid) or row['build']!=provenance.BUILD): return False
                pid=identity
                elapsed=row['elapsed']
                if not number(elapsed) or elapsed<last: return False
                last=elapsed
                event=row['event']
                if phase=='start' and event=='start':
                    if row.get('profile_memory',False) is not False: return False
                    requested=row['requested']; limit=row['rss_limit']
                    if not count(requested) or not 3600<=requested<=14400 or not count(limit) or not 32*1048576<=limit<=512*1048576: return False
                    if not count(row['anchor']) or not row['anchor']: return False
                    phase='sample'
                elif phase=='sample' and event=='sample':
                    if (row['uncertain']!=0 or not count(row['rss']) or not 0<row['rss']<=limit
                            or not count(row['fds']) or row['fds']>512 or not count(row['sent']) or not count(row['done'])
                            or not last_sent<=row['sent'] or not last_done<=row['done']<=row['sent']): return False
                    last_sent,last_done=row['sent'],row['done']; samples+=1
                elif phase=='sample' and event=='summary':
                    summary=row['summary']; load_seconds=row['load_seconds']
                    if (samples<2 or row['unexpected']!=0 or row['uncertain']!=0 or not count(row['switches']) or not row['switches']
                            or not count(row['deferrals']) or not row['deferrals'] or row['anchor_cancelled'] is not True
                            or not number(load_seconds) or not requested<=load_seconds<=elapsed+.001
                            or not isinstance(summary,dict) or set(summary)-{'done','cancelled','failed'}
                            or any(not count(v) for v in summary.values()) or not summary.get('done')
                            or not count(row['sent']) or row['sent']!=last_sent or sum(summary.values())!=row['sent']
                            or summary.get('done',0)<last_done or not count(row['errors']) or not count(row['cancelled'])
                            or summary.get('failed',0)!=row['errors'] or summary.get('cancelled',0)!=row['cancelled']): return False
                    phase='passed'
                elif phase=='passed' and event=='passed':
                    if row['requested']!=requested or elapsed+.001<load_seconds: return False
                    phase=None
                else: return False
        return phase is None
    except (OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError): return False


def verified_record(item,key,fp):
    if item.get('criterion')!=key or item.get('component_fingerprint')!=fp: return 'pending'
    status=evaluate(item,__version__,fp)
    if status!='passed': return status
    try:
        p=Path(item['path'])
        if not p.is_file() or p.is_symlink() or file_digest(p)!=item['sha256']: return 'pending'
        if key in ('codex','agy','handoff','pipeline','natural_quota') and item['type']!='real_provider':
            return 'pending'
        if key=='stress' and (item['type']!='integration_mock' or not sustained(p)): return 'pending'
        if key=='reboot':
            data=json.loads(p.read_text())
            probe=data['probe']
            if (item['type']!='owner_verified' or data['status']!='verified'
                    or probe['build']!=provenance.BUILD or probe['version']!=__version__
                    or not data['verified_boot'] or data['verified_boot']==probe['boot']
                    or not all(probe[k] for k in ('task','project','workflow','job','home'))): return 'pending'
        if key=='natural_quota':
            if not attest(item,json.loads(p.read_text())): return 'pending'
    except (KeyError,OSError,ValueError,TypeError,AttributeError,sqlite3.Error): return 'pending'
    return status


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--record',choices=CHECKS)
    p.add_argument('--status',choices=STATES)
    p.add_argument('--evidence',type=Path)
    p.add_argument('--observe',type=Path,help='Приватний каталог інсталяції з runtime.db')
    p.add_argument('--type',choices='unit integration_mock local_integration real_provider owner_verified static_analysis'.split(),default='owner_verified')
    p.add_argument('--cli-versions',default='unknown')
    p.add_argument('--attest-transition',type=int)
    p.add_argument('--home',type=Path)
    args=p.parse_args()
    if args.observe:
        print(json.dumps(quota_events(args.observe.resolve())))
        return
    root=private_dir(Path.home()/'.local/share/ai-orchestrator-readiness')
    root=private_dir(root/__version__)
    fp=fingerprint()
    if args.record:
        if not args.status or not args.evidence: p.error('--status і --evidence обов’язкові')
        path=args.evidence
        if not path.is_file() or path.is_symlink() or not path.stat().st_size: p.error('Потрібен звичайний непорожній файл')
        item=dict(status=args.status,version=__version__,fingerprint=fp,criterion=args.record,
                  component_fingerprint=fp,type=args.type,path=str(path.resolve()),cli_versions=args.cli_versions,
                  environment=[platform.system(),platform.machine(),platform.python_version(),sqlite3.sqlite_version],
                  date=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                  source='owner',limitations='Потрібна перевірка власником',sha256=file_digest(path))
        if args.record=='natural_quota' and args.status=='passed':
            if not args.home or not args.attest_transition: p.error('Потрібні --home та --attest-transition ID')
            item.update(home=str(args.home.resolve()),attested_transition=args.attest_transition)
        if verified_record(item,args.record,fp)!=args.status: p.error('Джерело не підтверджує цей критерій')
        with tempfile.NamedTemporaryFile('w',dir=root,delete=False) as out:
            json.dump(item,out)
        os.replace(out.name,root/(args.record+'.json'))
    checks={}
    for key in CHECKS:
        path=root/(key+'.json')
        item=json.loads(path.read_text()) if path.exists() else {}
        checks[key]=verified_record(item,key,fp)
    print(json.dumps(dict(source='owner records',runtime_fingerprint=provenance.BUILD,automatic_release=False,version=__version__,fingerprint=fp,checks=checks),indent=2))


if __name__=='__main__': main()
