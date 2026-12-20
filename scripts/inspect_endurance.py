"""Read-only diagnostics of a retained offline endurance fixture (beta.3 onward)."""
import argparse
import contextlib
import json
from pathlib import Path
import sqlite3


def anchor_details(db, anchor):
    row=db.execute('''SELECT t.id,t.status,t.result,t.reason,t.created,t.updated,t.control,
        s.scheduled_at,s.next_retry_at,s.deadline,s.retries,s.dependency
        FROM tasks t LEFT JOIN schedule s ON s.task=t.id WHERE t.id=?''',(anchor,)).fetchone()
    if row is None:
        return {'id':anchor,'missing':True}
    result=dict(row)
    result['runs']=[dict(r) for r in db.execute('''SELECT id,agent,status,started,finished,returncode
        FROM runs WHERE task_id=? ORDER BY id''',(anchor,))]
    result['transitions']=[dict(r) for r in db.execute('''SELECT created,detail FROM events
        WHERE task_id=? AND kind='transition' ORDER BY id''',(anchor,))]
    return result


def inspect(root):
    root=Path(root).resolve(strict=True)
    path=root/'state-v6'/'runtime.db'
    if not path.is_file() or path.is_symlink():
        raise ValueError('Retained fixture runtime.db not found')
    # mode=ro (not immutable): include committed WAL transactions. No State(),
    # migrations, checkpoint or repair. Explicit path only; never the live HOME.
    with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        rows=db.execute('''SELECT t.id,t.project_id,p.path FROM task_text t JOIN projects p
            ON p.id=t.project_id WHERE t.prompt='idle deadline' ''').fetchall()
        if len(rows)!=1 or Path(rows[0]['path']).resolve()!=root/'project':
            raise ValueError('Not a recognized offline endurance fixture')
        anchor,project=rows[0]['id'],rows[0]['project_id']
        details=anchor_details(db,anchor)
        return {'anchor':details,'workload_status':dict(db.execute('''SELECT status,count(*) FROM tasks
            WHERE project_id=? AND id<>? GROUP BY status''',(project,anchor))),
            'runtime':[dict(r) for r in db.execute('SELECT * FROM runtime_state WHERE project_id=?',(project,))],
            'integrity_check':[r[0] for r in db.execute('PRAGMA integrity_check')],
            'foreign_key_violations':len(db.execute('PRAGMA foreign_key_check').fetchall())}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path,help='retained temporary fixture directory from stopped event')
    args=parser.parse_args()
    try:
        print(json.dumps(inspect(args.root),ensure_ascii=False,indent=2))
    except (OSError,ValueError,sqlite3.Error) as exc:
        parser.exit(2,f'Diagnostics unavailable: {exc}\n')
