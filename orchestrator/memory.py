"""Project scoped recall. Keep private inputs out of retrieval and handoffs."""
import re
import time
from .events import SECRET


def sensitive(value):
    return bool(SECRET.search(value) or re.search(r'-----BEGIN .*PRIVATE KEY-----',value))


def remember(state, project, kind, body, *, conversation=None, message=None, source='user',
             trust='user', priority=5, event=None, replaces=None):
    if sensitive(body): return None
    db=state.db
    with db:
        if replaces is not None:
            if not db.execute('UPDATE memory_items SET active=0 WHERE project_id=? AND id=? AND active=1',
                              (project,replaces)).rowcount:
                raise ValueError('Немає активного запису')
        label=kind if kind in ('dependency','resolved_issue') else None
        key=db.execute('''INSERT INTO memory_items(project_id,conversation_id,kind,body,message_id,
            source,created,priority,trust,event_id,replaces) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
            (project,conversation,"architecture" if label else kind,None if message else body,message,source,time.time(),
             priority,trust,event,replaces)).lastrowid
        if label: db.execute('INSERT INTO memory_labels VALUES(?,?)',(key,label))
        return key


def recall(state, project, query, conversation=None, since=0):
    words=list(dict.fromkeys(re.findall(r'\w+',query[:4096])))[:16]
    if not words: return []
    if not state.db.in_transaction and state.one(
        "SELECT 1 FROM memory_items WHERE project_id=? AND active=1 AND trust='history' LIMIT 1",(project,)
    ):
        from .history import revalidate_project_history
        revalidate_project_history(state,project)
    match=' OR '.join('"'+word+'"' for word in words)
    return state.all("""SELECT m.id,m.category kind,m.trust,m.source,
        snippet(memory_fts,0,'[',']',' … ',48) excerpt FROM memory_fts
        JOIN tagged m ON m.id=memory_fts.rowid
        WHERE memory_fts MATCH ? AND m.project_id=? AND m.active AND m.created>?
        AND NOT (m.trust='history' AND EXISTS(
            SELECT 1 FROM native_history_quarantine q
            WHERE q.project_id=m.project_id AND (q.agent||'/'||q.session_id)=m.source
        ))
        ORDER BY (m.conversation_id IS ?) DESC,m.priority DESC,bm25(memory_fts),m.created DESC LIMIT 30""",
        (match,project,since,conversation))


def manage(state,pid,action,value=None,text=None):
    import json
    from pathlib import Path
    from .schema import KINDS
    from .state import ensure_private
    kinds=KINDS+('dependency','resolved_issue')
    if action=='stats':
        return dict(state.all('SELECT category,count(*) FROM tagged WHERE project_id=? AND active GROUP BY category',(pid,)))
    if not value: raise ValueError('Потрібен аргумент')
    if action in ('export','import-trusted'):
        path=Path(value).expanduser().resolve()
        ensure_private(path)
        if action=='export':
            with path.open('x',encoding='utf8') as out:
                path.chmod(0o600)
                for r in state.db.execute("""SELECT category,content FROM tagged WHERE project_id=?
                        AND active AND source='user' AND message_id IS NULL""",(pid,)):
                    if not sensitive(r[1]): print(json.dumps(list(r),ensure_ascii=False),file=out)
            return str(path)
        if path.stat().st_size>2**20: raise ValueError('Імпорт до 1 MiB')
        rows=[json.loads(line) for line in path.read_text().splitlines()]
        for kind,body in rows:
            if kind not in kinds or not isinstance(body,str) or sensitive(body): raise ValueError('Неприпустимий запис')
        for kind,body in rows: remember(state,pid,kind,body,source='import',trust='claim')
        return len(rows)
    if action=='add':
        if value not in kinds or not text or sensitive(text): raise ValueError('Перевірте тип і текст')
        return remember(state,pid,value,text)
    row=state.one('SELECT category FROM tagged WHERE project_id=? AND id=?',(pid,int(value)))
    if not row: raise ValueError('Невідомий ID')
    if action=='edit':
        if not text or sensitive(text): raise ValueError('Перевірте текст')
        return remember(state,pid,row[0],text,replaces=int(value))
    with state.db:
        if action=='archive':
            state.db.execute('UPDATE memory_items SET active=0 WHERE project_id=? AND id=?',(pid,value))
        elif action=='delete':
            state.db.execute('UPDATE memory_items SET replaces=NULL WHERE project_id=? AND replaces=?',(pid,value))
            state.db.execute('DELETE FROM memory_items WHERE project_id=? AND id=?',(pid,value))
        else: raise ValueError('Дія')
    return value
