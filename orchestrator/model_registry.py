"""Scoped, read-only model discovery and conservative first-launch planning.
No inference requests, native config writes, or claims about model quality.
"""
from dataclasses import dataclass, asdict
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time

EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra')
LEVELS = ('simple', 'standard', 'complex', 'critical', 'unknown')
MODEL_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z')
CACHE_TTL = 900


def valid_id(value):
    return isinstance(value, str) and MODEL_ID.fullmatch(value) is not None


def validate_preferences(value):
    if not isinstance(value, dict) or set(value)-{'codex','agy'}:
        raise ValueError('model_preferences: codex|agy')
    for agent, levels in value.items():
        if not isinstance(levels, dict) or set(levels)-set(LEVELS):
            raise ValueError('model_preferences: invalid complexity')
        for ids in levels.values():
            if not isinstance(ids, list) or len(ids)>32 or not all(valid_id(x) for x in ids) or len(set(ids))!=len(ids):
                raise ValueError('model_preferences: expected distinct model IDs')
    return {a:{k:list(v) for k,v in levels.items()} for a,levels in value.items()}


def classify_task(prompt):
    from .memory import sensitive
    if sensitive(prompt):
        return {'kind':'unknown','complexity':'unknown','reason':'sensitive','score':0,'signals':[]}
    # Bounded local heuristics. Count distinct signals, not repeated words.
    text=prompt[:32768].casefold()
    patterns = {
        'review': r'\b(review|audit|security)\b|аудит|ревізі|перевір.*код',
        'debug': r'\b(debug|traceback|fix|regression)\b|помилк|виправ|регресі',
        'implementation': r'\b(implement|refactor|develop|create)\b|реаліз|розроб|створи|рефактор',
        'documentation': r'\b(readme|documentation|docs|translate)\b|документац|переклад',
        'testing': r'\b(test|tests|benchmark)\b|тест|бенчмарк',
    }
    matches=[k for k,p in patterns.items() if re.search(p,text)]
    kind=matches[0] if len(matches)==1 else 'mixed' if matches else 'unknown'
    signals=[]; score=0
    def add(name, weight, condition):
        nonlocal score
        if condition: signals.append(name); score+=weight
    add('implementation_or_debug',2,any(k in matches for k in ('implementation','debug')))
    add('review',2,'review' in matches)
    add('multiple_goals',2,len(matches)>1)
    add('architecture_or_migration',3,bool(re.search(r'\b(architecture|migration|distributed|schema|refactor)\b|архітектур|міграці|розподілен|рефактор',text)))
    add('security_or_integrity',3,bool(re.search(r'\b(security|vulnerability|deadlock|race condition|data loss|corruption|authentication)\b|безпек|вразлив|втрат[аи] даних|цілісност|автентифікац|взаємоблок',text)))
    add('multi_step',2,len(re.findall(r'(?m)^\s*(?:\d+[.)]|[-*])\s+',text))>=3)
    add('large_input',1,len(prompt)>1500)
    add('very_large_input',1,len(prompt)>6000)
    # Unknown does not imply easy; explicit high-risk signals override length.
    if score>=7: complexity='critical'
    elif score>=4: complexity='complex'
    elif score>=2 or kind=='testing': complexity='standard'
    elif kind=='documentation' and len(prompt)<=400: complexity='simple'
    else: complexity='unknown'
    return {'kind':kind,'complexity':complexity,'reason':'local_heuristic','score':score,'signals':signals}


@dataclass(frozen=True)
class Capability:
    agent: str
    model: str
    efforts: tuple = ()
    default_effort: str | None = None
    default: bool = False
    family: str | None = None
    modalities: tuple = ()


def parse_codex(data):
    if not isinstance(data,list) or len(data)>400: raise ValueError('invalid model catalog')
    rows=[]; seen=set()
    for item in data:
        if not isinstance(item,dict): raise ValueError('invalid model entry')
        if item.get('hidden') is True: continue
        model=item.get('model',item.get('id'))
        if not valid_id(model) or model in seen: raise ValueError('invalid or duplicate model ID')
        seen.add(model)
        supported=item.get('supportedReasoningEfforts',[])
        if not isinstance(supported,list): raise ValueError('invalid effort list')
        efforts=tuple(e for e in EFFORTS if any(isinstance(x,dict) and x.get('reasoningEffort')==e for x in supported))
        default=item.get('defaultReasoningEffort')
        modalities=item.get('inputModalities',[])
        rows.append(Capability('codex',model,efforts,default if default in efforts else None,
                               item.get('isDefault') is True,None,
                               tuple(x for x in ('text','image','audio','video') if isinstance(modalities,list) and x in modalities)))
    return rows


def choose_effort(profile, capability, cap='high'):
    if profile['complexity']=='unknown': return None
    wanted={'simple':'low','standard':'medium','complex':'high','critical':'xhigh'}[profile['complexity']]
    ceiling=min(EFFORTS.index(wanted),EFFORTS.index(cap))
    supported=[e for e in capability.efforts if e in EFFORTS and EFFORTS.index(e)<=ceiling]
    # Never silently use none/minimal for coding; preserve native default if
    # the model has no supported effort at or below the requested ceiling.
    supported=[e for e in supported if EFFORTS.index(e)>=EFFORTS.index('low')]
    return max(supported,key=EFFORTS.index,default=None)


def scope(agent,cfg,cwd):
    from .usage import account_scope, _stat_tag, _probe_env
    spec=cfg['agents'][agent]; env=_probe_env(spec)
    directory=Path(cwd).resolve()
    binary=shutil.which(spec['command'][0],path=env.get('PATH'))
    # Also invalidate on binary replacement or layered project config changes.
    h=hashlib.sha256((account_scope(agent,cfg)[0]+'|'+str(directory)+'|'+str(binary)).encode())
    if binary: h.update(_stat_tag(Path(binary)).encode())
    home=Path(env.get('HOME') or Path.home())
    if agent=='codex':
        h.update(_stat_tag(Path(env.get('CODEX_HOME') or home/'.codex')/'requirements.toml').encode())
    for parent in (directory,*directory.parents):
        for relative in ('.codex/config.toml','.codex/requirements.toml','.gemini/settings.json','.agents/mcp_config.json'):
            p=parent/relative; h.update((str(p)+':'+_stat_tag(p)).encode())
    return h.hexdigest()


def _cache(root,agent): return Path(root)/('model-registry-'+agent+'.json')


def cached(root,cfg,agent,cwd,now=None):
    now=time.time() if now is None else now
    try:
        p=_cache(root,agent)
        if p.is_symlink() or p.stat().st_size>262144: return None
        data=json.loads(p.read_text())
        if data['version']!=1 or data['scope']!=scope(agent,cfg,cwd) or not 0<=now-data['observed_at']<min(CACHE_TTL,cfg['model_cache_seconds']): return None
        if not isinstance(data['models'],list) or not data['models'] or len(data['models'])>400: return None
        seen=set()
        for row in data['models']:
            if row['agent']!=agent or not valid_id(row['model']) or row['model'] in seen or not isinstance(row['efforts'],list) or any(e not in EFFORTS for e in row['efforts']) or type(row['default']) is not bool: return None
            seen.add(row['model'])
        if data.get('configured_model') is not None and not valid_id(data['configured_model']): return None
        return data
    except (OSError,ValueError,TypeError,KeyError,AttributeError): return None


def refresh(root,cfg,agent,cwd):
    from .failover import standard
    from .usage import codex_limits, _codex_probe_env_and_args, _run_readonly_cli, _probe_env
    from .routing import parse_models, family_of
    from .mcp import atomic_json
    from .state import private_dir
    spec=cfg['agents'][agent]
    if not standard(spec,agent): raise ValueError('custom CLI: metadata discovery disabled')
    before=scope(agent,cfg,cwd)
    configured=None; configured_effort=None
    if agent=='codex':
        env,args=_codex_probe_env_and_args(spec,cfg)
        data=codex_limits(spec['command'],timeout=15,env=env,global_args=args,catalog=True,cwd=Path(cwd))
        rows=parse_codex(data['data'])
        configured=data.get('configured_model'); configured_effort=data.get('configured_effort')
        if configured is not None and not valid_id(configured): raise ValueError('invalid configured model')
        if configured_effort not in EFFORTS: configured_effort=None
    else:
        rc,out,err=_run_readonly_cli(spec['command']+['models'],env=_probe_env(spec),cwd=cwd,timeout=15)
        from .quota import strip_agy_startup
        if rc or re.search(r'(?im)\b(?:error|fatal)\b',strip_agy_startup(err)): raise ValueError('agy models failed')
        rows=[Capability('agy',m,family=family_of(m)) for m in parse_models(out)]
    if not rows: raise ValueError('empty model catalog')
    if before!=scope(agent,cfg,cwd): raise ValueError('CLI profile changed during discovery')
    data={'version':1,'scope':before,'observed_at':time.time(),'models':[asdict(row) for row in rows],
          'configured_model':configured,'configured_effort':configured_effort}
    private_dir(Path(root)); atomic_json(_cache(root,agent),data)
    return data


def codex_plan(root,cfg,cwd,profile,*,discover=True):
    """Return only supported overrides. Native config model and manual CLI win."""
    from .failover import standard
    policy=cfg['routing_policy']
    if policy.get('mode')!='adaptive' or not policy.get('auto_reasoning',True) or not standard(cfg['agents']['codex'],'codex') or cfg.get('codex_model') or profile['complexity']=='unknown': return None
    try:
        data=cached(root,cfg,'codex',cwd)
        if data is None and discover: data=refresh(root,cfg,'codex',cwd)
        if data is None: return None
        rows=[Capability(**row) for row in data['models']]
        pinned=data.get('configured_model')
        prefs=policy.get('model_preferences',{}).get('codex',{}).get(profile['complexity'],[])
        defaults=[r for r in rows if r.default]
        order=[pinned] if pinned else list(prefs)+([defaults[0].model] if len(defaults)==1 else [])
        for model in order:
            row=next((r for r in rows if r.model==model),None)
            if row is None: continue
            effort=choose_effort(profile,row,policy.get('max_reasoning','high'))
            if effort: return {'model':model,'reasoning':effort,'task_profile':profile,'source':'codex model/list','reason':'supported_effort','observed_at':data['observed_at']}
        return None
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,TimeoutError,subprocess.SubprocessError): return None


def rank_agy_models(routes,profile,policy,now,ttl,blocked):
    """Explicit preferences only, inside measured available family slots.
    No inference of reasoning from model names; preserve family quota order.
    """
    from .routing import assess, route_key
    prefs=policy.get('model_preferences',{}).get('agy',{}).get(profile['complexity'],[])
    if not prefs: return None
    before=[r[1] for r in routes]
    for family in dict.fromkeys(r[0] for r in routes):
        indices=[i for i,(f,m,w) in enumerate(routes) if f==family and {'5h','weekly'}<=w.keys() and route_key(f) not in blocked and 'agy:model:'+m not in blocked and assess(w,routes.observed_at,now,ttl).availability=='available']
        ranked=sorted((routes[i] for i in indices),key=lambda r:prefs.index(r[1]) if r[1] in prefs else len(prefs))
        for i,row in zip(indices,ranked): routes[i]=row
    after=[r[1] for r in routes]
    return {'task_profile':profile,'reason':'configured_preferences','source':'agy models + measured quota','model_order':after} if after!=before else None
