"""Select only model IDs actually advertised by agy; route by measured quota family."""
import os,re,subprocess,time,json
from pathlib import Path
from .quota import parse_usage, strip_agy_startup
GEMINI='Gemini Models'; CLAUDE='Claude and GPT models'
FAMILIES=(GEMINI,CLAUDE)

def family_of(model):
    if model.startswith('gemini-'): return GEMINI
    if model.startswith(('claude-','gpt-','openai-')): return CLAUDE
    return None

def parse_models(text):
    result=[]
    text=strip_agy_startup(text)
    try:
        data=json.loads(text)
        if isinstance(data,dict): data=data.get('models')
        if isinstance(data,list):
            text='\n'.join(str(x.get('id',x.get('name','')) if isinstance(x,dict) else x) for x in data)
    except ValueError: pass
    for line in text.splitlines():
        parts=line.strip(' │|\t*').split(None,1)
        if not parts: continue
        slug=parts[0]
        if re.fullmatch(r'[a-z][a-z0-9.-]*',slug) and family_of(slug) and slug not in result: result.append(slug)
    return result

def probe_agy(spec,args,cwd):
    from .engine import env_for
    cmd=list(spec['command']); cmd[0]=os.path.expanduser(cmd[0])
    return subprocess.run(cmd+args,cwd=cwd,env=env_for(spec),capture_output=True,text=True,errors='replace',stdin=subprocess.DEVNULL,timeout=35)

def models_for(cfg,cwd,root=None):
    spec=cfg['agents']['agy']
    cache=Path(root)/'models.json' if root else None
    from .mcp import read_json,atomic_json
    from .usage import account_scope
    key=account_scope('agy',cfg)[0]
    if cache and cache.exists() and 0<=time.time()-cache.stat().st_mtime<cfg.get('model_cache_seconds',900):
        try:
            data=read_json(cache)
            if data.get('key')==key: return parse_models(json.dumps(data['models']))
        except (RuntimeError,KeyError): pass
    m=probe_agy(spec,['models'],cwd)
    models=parse_models(m.stdout) if not m.returncode else []
    if cache and models: atomic_json(cache,{'key':key,'models':models})
    return models


def probe_routes(cfg,cwd,root=None):
    spec=cfg['agents']['agy']; extra=spec.get('extra_args',[])
    if not cfg['agy_auto_models'] or cfg.get('agy_quota_family') or any(a in ('--model','-m') or a.startswith(('--model=','-m=')) for a in extra): return Routes()
    try:
        models=models_for(cfg,cwd,root)
        if not models: return Routes()
        from .usage import shared_agy_usage
        probe_res=shared_agy_usage(Path(root) if root is not None else None,spec,cwd,timeout=35.0,cfg=cfg)
        if probe_res.source == 'agy usage table (rounded)': return Routes()
        raw_usage=probe_res.raw_data
        obs_at=probe_res.observed_at
        groups={name.casefold():windows for name,windows in parse_usage(raw_usage)}
        routes=Routes()
        routes.observed_at=obs_at
        for family in FAMILIES:
            candidates=[x for x in models if family_of(x)==family]; windows=groups.get(family.casefold())
            if not candidates or not windows: continue
            preferred=cfg['agy_model_preferences'].get(family,[])
            for model in dict.fromkeys([x for x in preferred if x in candidates]+candidates):
                routes.append((family,model,windows))
        selected=cfg.get('selected_model')
        if selected:
            if selected not in models: raise RuntimeError('agy models не підтвердив модель')
            routes.sort(key=lambda r:r[1]!=selected)
            if not routes or routes[0][1]!=selected: raise RuntimeError('Немає виміряних вікон для обраної моделі')
        return routes
    except (ValueError,OSError,subprocess.SubprocessError,TypeError,NotImplementedError): return Routes()

def route_key(family): return 'agy:'+family

def measured_deadline(windows,now,cooldown):
    # A local recheck deadline is not an observed reset.
    deadlines=[]
    for window in windows.values():
        if window['remaining']!=0: continue
        reset=window.get('reset')
        if reset is None or reset<=now: deadlines.append(now+min(120,max(1,cooldown)))
        elif reset>now: deadlines.append(reset)
    return max(deadlines,default=None)


def quota_status(window, observed, ttl, now):
    if window is None: return 'temporarily_unavailable'
    if window.get('disabled') is True:
        return 'disabled' if observed<=now<observed+ttl else 'stale'
    if window.get('reset') is not None and window['reset']<=now: return 'expired'
    if now<observed or now-observed>=ttl: return 'stale'
    if window.get('remaining') is None: return 'unknown'
    return 'exhausted' if window['remaining']==0 else 'available'


def observe(state, groups, ttl, source='agy usage', observed_at=None):
    now=time.time()
    obs=float(observed_at) if observed_at is not None else now
    with state.db:
        state.db.executemany('''INSERT INTO quota_observations(route,window,remaining,reset,observed,ttl,source,status)
            VALUES(?,?,?,?,?,?,?,?)''',((route_key(family),key,v['remaining'],v['reset'],obs,ttl,source,
            quota_status(v,obs,ttl,now)) for family,windows in groups for key,v in windows.items()))


    return obs


class Routes(list):
    observed_at=None


def measured_routes(state,cfg,cwd,budget=None):
    ttl=cfg['quota_ttl']
    routes=Routes()
    for attempt in range(2):
        if budget:
            state.write('UPDATE budgets SET probes=probes+1 WHERE id=?',(budget,))
        previous=routes
        probed=probe_routes(cfg,cwd,state.root)
        obs_ts=getattr(probed,'observed_at',None)
        routes=Routes(probed)
        groups={family:windows for family,_,windows in routes}
        routes.observed_at=observe(state,groups.items(),ttl,observed_at=obs_ts)
        if not routes:
            state.write("""INSERT INTO quota_observations(route,observed,ttl,source,status)
                        VALUES('agy',?,?,'agy usage','temporarily_unavailable')""",(time.time(),ttl))
        if not routes: return previous
        expired=any(v['reset'] and v['reset']<=time.time()
                    for windows in groups.values() for v in windows.values())
        if not expired or attempt: break
    return routes


def breaker(state,agent,model,seconds):
    rows=state.all('SELECT status,finished FROM runs WHERE agent=? AND model=? ORDER BY id DESC LIMIT 3',
                   (agent,model or ''))
    if len(rows)==3 and all(r[0] in ('network','crash','timeout','mcp_error') for r in rows):
        until=rows[0][1]+seconds
        if until>time.time():
            state.block('agy:model:'+model if agent=='agy' and model else agent,until,'circuit_open')
            return True
    return False


from dataclasses import dataclass


@dataclass(frozen=True)
class Assessment:
    availability: str
    observed_remaining: float | None
    observed_at: float
    observation_status: str
    observed_reset: float | None
    next_probe_at: float
    cooldown_until: float | None
    reason: str
    probe_attempts: int


def assess(windows,observed,now,ttl,probes=1):
    present=[v for v in windows.values() if v.get('remaining') is not None]
    worst=min(present,key=lambda v:v['remaining'],default={})
    states=[quota_status(w,observed,ttl,now) for w in windows.values()]
    status=next((key for key in ('expired','stale','unknown','temporarily_unavailable') if key in states),
                'available' if 'available' in states else 'unknown')
    empty=any(v['remaining']==0 for v in present)
    if empty:
        status=next((s for s in ('expired','stale') if any(v['remaining']==0 and
                    quota_status(v,observed,ttl,now)==s for v in present)),'exhausted')
    blocked=empty or status in ('stale','expired')
    deadline=measured_deadline(windows,now,ttl) if empty else None
    next_at=min(now+ttl,deadline or now+min(ttl,120))
    if status in ('expired','stale'): next_at=now+min(ttl,120)
    return Assessment('blocked' if blocked else 'available' if status=='available' else 'unknown',
                      worst.get('remaining'),observed,status,worst.get('reset'),next_at,
                      deadline if status=='exhausted' else None,status,probes)
