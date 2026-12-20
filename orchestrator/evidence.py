"""Structured observations are independent of the short human-readable summary."""
import time
import uuid


class Evidence:
    def __init__(self,state,run,agent,log):
        self.state,self.run,self.agent,self.log=state,run,agent,str(log)
        self.anonymous=None

    def record(self,event):
        if not event.kind.startswith('tool_'): return
        start=event.kind=='tool_started'
        if not event.key and start: self.anonymous=uuid.uuid4().hex
        key=event.key or self.anonymous or event.event_id or uuid.uuid4().hex
        if not start: self.anonymous=None
        failed=event.kind=='tool_failed'
        result='running' if start else 'failed' if failed else 'completed'
        tool=event.text.partition(' · ')[0]
        expected=failed and tool.split('.')[-1] in ('search_files','list_files','read_file')
        resolution='unknown_outcome' if start else 'expected_failure' if expected else 'unresolved' if failed else 'ok'
        now=time.time()
        self.state.db.execute("""INSERT INTO evidence(run_id,call_id,agent,tool,started,finished,
              result,exit_code,category,resolution,log) VALUES(?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(run_id,call_id) DO UPDATE SET finished=excluded.finished,
              result=excluded.result,exit_code=excluded.exit_code,category=excluded.category,
              resolution=excluded.resolution WHERE evidence.result='running' AND excluded.finished IS NOT NULL""",
              (self.run,key,self.agent,tool,now,None if start else now,result,event.code,
               'nonzero' if event.code else 'tool_error' if failed else None,resolution,self.log))

        if event.native:
            self.state.db.execute('''INSERT INTO native_operations VALUES(?,?,?,'unknown')
                ON CONFLICT(run,call_id) DO UPDATE SET argument_digest=coalesce(nullif(excluded.argument_digest,''),argument_digest)''',
                (self.run,key,event.digest))
        if event.job:
            self.state.db.execute("""INSERT OR IGNORE INTO evidence_jobs
                SELECT e.id,j.id FROM evidence e JOIN jobs j ON j.run_id=e.run_id
                WHERE e.run_id=? AND e.call_id=? AND j.id=? AND e.exit_code=j.exit_code""",
                (self.run,key,event.job))

    def resolve(self,failed,retry):
        from .verification import logs
        pair=self.state.all("""SELECT e.*,j.task_id,j.id operation,j.state,k.identity,j.exit_code actual,
            j.started began,j.finished ended,p.input_hash FROM evidence e
            JOIN evidence_jobs x ON e.id=x.item JOIN jobs j ON j.id=x.job
            JOIN operation_keys k ON k.job=j.id LEFT JOIN proofs p ON p.job=j.id
            WHERE e.id IN (?,?) ORDER BY e.id""",(failed,retry))
        if len(pair)!=2: raise ValueError('Немає зіставних операцій')
        a,b=pair
        if (a['id']!=failed or a['run_id']!=self.run or a['resolution']!='unresolved'
                or a['state']!='failed' or not a['actual'] or b['state']!='completed'
                or b['actual']!=0 or b['result']!='completed' or a['ended']>b['began']
                or any(a[k]!=b[k] for k in ('task_id','tool','identity','input_hash'))
                or not logs(self.state,b['operation'])):
            raise ValueError('Повтор не підтверджено')
        with self.state.db:
            row=self.state.db.execute("""UPDATE evidence SET resolution='resolved',retry_id=?
                WHERE id=? AND run_id=? AND resolution='unresolved'""",(retry,failed,self.run))
            if not row.rowcount: raise ValueError('Доказ уже змінено')
            self.state.db.execute("INSERT INTO resolutions VALUES(?,?,'job',?)",(failed,b['operation'],time.time()))

    def manual(self,item,reason):
        from .memory import sensitive
        if not reason.strip() or sensitive(reason): raise ValueError('Потрібна причина без секретів')
        with self.state.db:
            if not self.state.db.execute("""UPDATE evidence SET resolution='explicit_manual_resolution'
                WHERE id=? AND run_id=? AND resolution='unresolved'""",(item,self.run)).rowcount:
                raise ValueError('Немає невирішеної помилки')
            self.state.db.execute("INSERT INTO resolutions VALUES(?,?,'user',?)",(item,reason[:512],time.time()))
