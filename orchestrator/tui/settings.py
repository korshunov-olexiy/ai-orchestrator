"""Two phase edits. Never send a private config or secret to a widget."""
import copy
import fcntl
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from ..engine import load_config
from ..mcp import atomic_json
from ..memory import sensitive
from ..state import private_dir
from .services import View


DEFAULTS=json.loads((Path(__file__).resolve().parents[2]/'config.example.json').read_text())


def leaves(data,prefix=''):
    for name,value in data.items():
        key=prefix+name
        if isinstance(value,dict) and value:
            yield from leaves(value,key+'.')
        else:
            yield key,value


FIELDS=dict(leaves(DEFAULTS))
BASIC=('full_access','require_mcp','order','auto_wait','wait_seconds','routing_policy.mode',
       'ui.mode','ui.theme','usage.enabled','language')
PROTECTED={k for k in FIELDS if k.startswith('agents.') or k in ('history','preflight')}


def display(key,value):
    raw=json.dumps(value,ensure_ascii=False)
    return 'приховано' if key in PROTECTED or sensitive(raw) else raw[:150]


def listing(ctx):
    values=load_config(ctx.root)
    def get(k):
        current=values
        for part in k.split('.'):
            current=current[part]
        return current
    return View('Параметри · секунди / байти',tuple(
        f"{k} = {display(k,get(k))} · типово {display(k,FIELDS[k])}" for k in FIELDS))


def read(root):
    path=root/'config.json'
    if path.is_symlink() or path.exists() and (not path.is_file() or path.stat().st_nlink!=1):
        raise ValueError('Потрібен звичайний config.json')
    raw=path.read_bytes() if path.exists() else b''
    return raw,hashlib.sha256(raw).hexdigest()


def prepare(ctx,v):
    key=v['key']
    if key in PROTECTED:
        raise ValueError('Команди й секрети редагуються окремо')
    raw,digest=read(ctx.root)
    data=json.loads(raw) if raw else {}
    node=data
    parts=key.split('.')
    for part in parts[:-1]:
        node=node.setdefault(part,{})
    default=FIELDS[key]
    old=node.get(parts[-1],default)
    if v['reset']:
        value=copy.deepcopy(default)
    else:
        if not v['value'].strip() or sensitive(v['value']):
            raise ValueError('Введіть значення без секретів')
        try:
            value=v['value'] if type(default)==str else json.loads(v['value'])
        except ValueError:
            raise ValueError('Введіть коректне JSON-значення') from None
        if (default is not None and type(value)!=type(default) or
                default is None and value is not None and type(value)!=str):
            raise ValueError('Неправильний тип параметра')
        if type(default)==int and value<0:
            raise ValueError('Потрібне невід’ємне ціле')
    node[parts[-1]]=value
    with tempfile.TemporaryDirectory(dir=ctx.root) as tmp:
        atomic_json(Path(tmp)/'config.json',data)
        try:
            load_config(Path(tmp))
        except (TypeError,ValueError,KeyError,AttributeError):
            raise ValueError('Параметри не пройшли load_config') from None
    return data,digest,f'{key}: {display(key,old)} → {display(key,value)}'


def edit(ctx,v):
    data,digest,description=prepare(ctx,v)
    revision=hashlib.sha256((digest+json.dumps(data,sort_keys=True)).encode()).hexdigest()
    if not v.get('revision'):
        return View('Перевірте зміну',(description,'Для майбутніх запусків. Активні завдання зберігають параметри.',),revision=revision)
    fd=os.open(ctx.root/'ui.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'r+b') as handle:
        fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        raw,current=read(ctx.root)
        if revision!=v['revision'] or current!=digest:
            raise ValueError('Конфігурація змінилася. Перегляньте повторно')
        if raw:
            directory=private_dir(ctx.root/'backups')
            with (directory/f'config-{time.time_ns()}.json').open('xb') as out:
                os.fchmod(out.fileno(),0o600)
                out.write(raw)
                out.flush()
                os.fsync(out.fileno())
        if read(ctx.root)[1]!=digest:
            raise ValueError('Виявлено паралельну зміну')
        atomic_json(ctx.root/'config.json',data)
    return View('Збережено',(description,'Перезапустіть TUI для нового режиму відображення.'))
