"""Read-only per-project aggregates. Never select a prompt or export row IDs."""
import csv
import json
import os
import time
from contextlib import closing
from datetime import datetime
from ..memory import sensitive
from ..gitstate import repo_root
from ..state import private_dir
from .services import Reader, View, safe

# Limit the contents of metadata to a closed set of event kinds and scalar keys.
SQL="""
WITH attempts AS (
 SELECT t.id task,t.status outcome,r.id run,r.agent,r.started,r.finished,r.status,
        coalesce(nullif(substr(r.model,1,100),''),'?') model,
        coalesce(nullif(substr(r.quota_family,1,80),''),'?') family,
        CASE WHEN json_valid(p.observation) THEN json_extract(p.observation,'$.origin') END origin,
        coalesce(s.role,'dialog') role,
        (SELECT json_extract(e.detail,'$.task_profile.kind') FROM events e
         WHERE e.task_id=t.id AND e.kind='routing_decision' AND json_valid(e.detail)
         ORDER BY e.id DESC LIMIT 1) kind,
        (SELECT json_extract(e.detail,'$.reasoning') FROM events e
         WHERE e.task_id=t.id AND e.kind='routing_capability_decision' AND e.created<=r.started
         AND json_valid(e.detail) AND json_extract(e.detail,'$.model')=r.model
         AND NOT EXISTS (SELECT 1 FROM runs prev WHERE prev.task_id=t.id AND prev.id<r.id AND prev.started>=e.created)
         ORDER BY e.id DESC LIMIT 1) effort,
        EXISTS(SELECT 1 FROM runs prev WHERE prev.task_id=t.id AND prev.id<r.id) repeated,
        CASE WHEN r.finished>=r.started THEN (r.finished-r.started)*1000 END ms,
        CASE WHEN NOT EXISTS(SELECT 1 FROM runs prev WHERE prev.task_id=t.id AND prev.id<r.id)
             AND r.started>=t.created THEN (r.started-t.created)*1000 END wait_ms
 FROM tasks t JOIN runs r ON t.id=r.task_id LEFT JOIN execution_provenance p ON p.run=r.id
 LEFT JOIN steps s ON s.task=t.id
 WHERE t.project_id=:project AND r.started BETWEEN :start AND :end AND (:agent='' OR r.agent=:agent)
), selected AS (
 SELECT *,CASE origin WHEN 'integration_mock' THEN 'mock' WHEN 'local_cli' THEN 'local_cli'
                     ELSE 'unknown' END source,coalesce(kind,role) category
 FROM attempts
), filtered AS MATERIALIZED (
 SELECT * FROM selected WHERE (:source='' OR source=:source) AND (:model='' OR model=:model)
 AND (:category='' OR category=:category)
), ranked AS (
 SELECT *,row_number() OVER (PARTITION BY agent,source ORDER BY ms IS NULL,ms) pos,
 count(ms) OVER (PARTITION BY agent,source) n FROM filtered
), stats AS (
 SELECT agent,source,count(distinct task) tasks,count(*) attempts,
 count(distinct case when outcome='done' then task end) done,
 count(distinct case when outcome='failed' then task end) failed,
 count(distinct case when outcome='cancelled' then task end) cancelled,
 count(distinct case when outcome IN ('uncertain','interrupted') then task end) uncertain,
 sum(status='success') successful_runs,sum(status='quota') quota,sum(repeated) retries,
 max(n) latency_n,round(avg(case when pos in ((n+1)/2,(n+2)/2) then ms end),2) median_ms,
 round(max(case when pos=(95*n+99)/100 then ms end),2) p95_ms,
 round(avg(wait_ms),2) first_wait_ms,count(wait_ms) wait_n
 FROM ranked GROUP BY agent,source
), tokens AS (
 SELECT f.agent,f.source,
 sum(case when json_type(e.detail,'$.input_tokens')='integer' then json_extract(e.detail,'$.input_tokens') end) input_tokens,
 sum(case when json_type(e.detail,'$.output_tokens')='integer' then json_extract(e.detail,'$.output_tokens') end) output_tokens,
 sum(case when json_type(e.detail,'$.cached_input_tokens')='integer' then json_extract(e.detail,'$.cached_input_tokens') end) cached_tokens
 FROM filtered f JOIN events e ON e.task_id=f.task AND e.run_id=f.run
 WHERE e.kind='ui.context_updated' AND json_valid(e.detail) GROUP BY f.agent,f.source
), transitions AS (
 SELECT f.agent,f.source,count(*) switches FROM filtered f JOIN failover_transitions x ON x.source=f.run
 WHERE x.destination_started_at IS NOT NULL GROUP BY f.agent,f.source
), commands AS (
 SELECT f.agent,f.source,count(*) jobs,sum(j.state='uncertain') uncertain_jobs FROM filtered f
 JOIN jobs j ON j.run_id=f.run AND j.project_id=:project GROUP BY f.agent,f.source
)
SELECT stats.*,coalesce(switches,0) switches,coalesce(jobs,0) jobs,coalesce(uncertain_jobs,0) uncertain_jobs,
       input_tokens,output_tokens,cached_tokens
FROM stats LEFT JOIN tokens USING(agent,source) LEFT JOIN transitions USING(agent,source)
LEFT JOIN commands USING(agent,source) ORDER BY agent,source
"""
DETAIL=SQL.split('), ranked AS')[0]+""")
SELECT agent,source,model requested_model,family,coalesce(effort,'?') requested_effort,category,count(*) samples
FROM filtered GROUP BY agent,source,model,family,effort,category
ORDER BY samples DESC,agent,source,model,family,requested_effort,category LIMIT 51 OFFSET :offset
"""


def report(ctx,v):
    end=time.time()
    days=v.get('days') or 0
    if not 0<=days<=36500:
        raise ValueError('Період 0–36500 днів')
    params=dict(start=end-days*86400 if days else 0,end=end,offset=50*((v.get('page') or 1)-1))
    for name in ('agent','source','model','category'):
        params[name]=v.get(name,'')
    with closing(Reader(ctx.root)) as db:
        db.db.execute('BEGIN')
        params['project']=db.project(repo_root(ctx.path))
        stats,details,checks,unassigned=[],[],[],[]
        if params['project']:
            stats=[dict(r) for r in db.all(SQL,params)]
            details=[dict(r) for r in db.all(DETAIL,params)]
            if not any(params[k] for k in ('source','agent','model','category')):
                unassigned=[dict(r) for r in db.all('''select status,count(*) total from tasks t
                    where project_id=:project and created between :start and :end
                    and not exists(select 1 from runs where task_id=t.id) group by status''',params)]
                checks=[dict(r) for r in db.all("""select status,count(*) total from checks
                    where project=:project and created between :start and :end group by status""",params)]
    for row in stats+details+checks+unassigned:
        for key,value in row.items():
            if isinstance(value,str):
                row[key]=safe(value)[:100] if not sensitive(value) else '?'
    return dict(days=days,groups=stats,details=details[:50],more=len(details)>50,checks=checks,unassigned=unassigned)


def export(ctx,data,fmt):
    if fmt not in ('csv','json'):
        raise ValueError('Формат')
    directory=private_dir(ctx.root/'exports')
    path=directory/f'statistics-{time.time_ns()}.{fmt}'
    with path.open('x',encoding='utf-8',newline='') as out:
        os.fchmod(out.fileno(),0o600)
        if fmt=='json':
            json.dump(data,out,ensure_ascii=False,allow_nan=False)
        else:
            writer=csv.writer(out)
            writer.writerow(('section','group','metric','value'))
            for section in ('groups','details','checks','unassigned'):
                for i,row in enumerate(data[section],1):
                    for name,value in row.items():
                        text=safe(value if value is not None else '?').replace('\n',' ').replace('\t',' ')
                        if text.lstrip().startswith(('=','+','-','@')):
                            text="'"+text
                        writer.writerow((section,i,name,text))
    return path


def analytics(ctx,v):
    data=report(ctx,v)
    lines=[]
    for row in data['groups']:
        lines.append(' · '.join(f'{k}={x if x is not None else "?"}' for k,x in row.items()))
    if data['groups']:
        lines.append('Заявлені модель і reasoning · підтверджені провайдером невідомі')
        lines.extend(' · '.join(map(str,r.values())) for r in data['details'])
    if data['more']:
        lines.append('Є наступна сторінка')
    if data['unassigned']:
        lines.append('Без спроб · '+str(data['unassigned']))
    if data['checks']:
        lines.append('Перевірки проєкту · '+str(data['checks']))
    if v.get('format'):
        lines.append(str(export(ctx,data,v['format'])))
    return View('Аналітика · '+datetime.now().strftime('%d.%m.%Y %H:%M'),tuple(lines))
