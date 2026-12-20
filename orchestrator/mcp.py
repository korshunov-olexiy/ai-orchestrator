"""Registration and lifecycle of the built-in project-scoped MCP server."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from . import __version__

NAME = 'ai-termux'
PORT = 18766
URL = f'http://127.0.0.1:{PORT}/mcp'
TOKEN_ENV = 'AI_AGENT_MCP_TOKEN'


def same_path(a,b):
    try: return os.path.samefile(a,b)
    except OSError: return False


def atomic_json(path,data):
    if path.is_symlink(): raise RuntimeError('MCP JSON є symlink; не замінюємо його.')
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.ai-agent-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(data,f,ensure_ascii=False,indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally: Path(tmp).unlink(missing_ok=True)


def read_json(path):
    if not path.exists(): return {}
    text=path.read_text(encoding='utf-8-sig')
    if not text.strip(): return {}  # legitimate empty config, not malformed nonempty JSON
    try: value=json.loads(text)
    except ValueError as exc: raise RuntimeError(f'Некоректний JSON: {path}, рядок {exc.lineno}, стовпець {exc.colno}. Виправ вручну; файл не змінено.') from None
    if not isinstance(value,dict): raise RuntimeError(f'MCP JSON має бути об’єктом: {path}')
    return value


def private_registration(path):
    import stat
    for p in (path.parent,path):
        meta=p.lstat()
        if meta.st_uid!=os.getuid() or meta.st_mode & 0o077 or stat.S_ISLNK(meta.st_mode):
            raise RuntimeError('Неприватна реєстрація MCP')
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink!=1:
        raise RuntimeError('Неприпустимий файл реєстрації MCP')
    with open(path,'rb',opener=lambda p,f:os.open(p,f|os.O_NOFOLLOW|os.O_NONBLOCK)) as stream:
        if not os.path.samestat(meta,os.fstat(stream.fileno())): raise RuntimeError('Реєстрація змінилася')
        return json.loads(stream.read(16384))


def settings(root):
    ref=root/'mcp-owner.json'
    if not ref.exists(): return read_json(root/'mcp-v4.json')
    if (root/'mcp-v4.json').exists(): raise RuntimeError('Конфлікт двох реєстрацій MCP')
    data=private_registration(ref)
    owner=Path(data['home'])
    registration=private_registration(owner/'mcp-v4.json')
    if not registration.get('configured') or registration_id(registration)!=data['registration']:
        raise RuntimeError('Реєстрація власника змінилася. Повторіть mcp link.')
    return registration


def registration_id(registration):
    import hashlib
    return hashlib.sha256(registration['token'].encode()).hexdigest()


def lease_dir():
    return Path.home()/'.cache/ai-orchestrator/registration'


def busy():
    import fcntl
    try:
        with (lease_dir()/'run.lock').open('rb') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except FileNotFoundError: return False
    except BlockingIOError: return True
    return False


def link(root,cfg,cwd,owner):
    """Share an existing registration by reference. Never rewrite global CLI files."""
    from .state import lock,private_dir
    ref=root/'mcp-owner.json'
    if owner is not None:
        owner=owner.expanduser().resolve(strict=True)
        if owner==root or (root/'mcp-v4.json').exists(): raise RuntimeError('Конфлікт власника MCP')
    with contextlib.ExitStack() as stack:
        stack.enter_context(lock(private_dir(lease_dir())))
        stack.enter_context(lock(root))
        if port_busy(): raise RuntimeError('Порт MCP зайнятий')
        if owner is None:
            ref.unlink(missing_ok=True)
            return
        registration=private_registration(owner/'mcp-v4.json')
        stack.enter_context(lock(owner))
        token=registration.get('token')
        if (not registration.get('configured') or not isinstance(token,str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}',token)
                or not valid_agy(servers(read_json(agy_config())).get(NAME),token)
                or NAME in servers(read_json(project_config(cwd)))
                or cfg['agents']['codex']['command']!=['codex']
                or cfg['agents']['codex'].get('env')
                or not codex_entry(cfg['agents']['codex'],cwd,token)):
            raise RuntimeError('Не підтверджено реєстрацію MCP')
        atomic_json(ref,dict(home=str(owner),registration=registration_id(registration)))


def agy_config(): return Path.home()/'.gemini/config/mcp_config.json'


def project_config(cwd): return Path(cwd)/'.agents/mcp_config.json'


def servers(data):
    entries=data.get('mcpServers',{})
    if not isinstance(entries,dict): raise RuntimeError('Неправильний mcpServers; очікується JSON object.')
    return entries


def agy_entry(token):
    return {'serverUrl':URL,'headers':{'Authorization':'Bearer '+token},'timeoutSeconds':630}


def valid_agy(entry, token):
    return isinstance(entry,dict) and entry.get('serverUrl',entry.get('url'))==URL and not entry.get('disabled') and isinstance(entry.get('headers'),dict) and entry['headers'].get('Authorization')=='Bearer '+token


def cli_call(spec,args,cwd,token=None):
    from .engine import env_for
    cmd=list(spec['command']); cmd[0]=os.path.expanduser(cmd[0]); env=env_for(spec)
    if token: env[TOKEN_ENV]=token
    return subprocess.run(cmd+args,cwd=cwd,env=env,stdin=subprocess.DEVNULL,capture_output=True,text=True,errors='replace',timeout=30)


def named_listing(text):
    # Both CLIs have a human-readable list. Match a whole name, not a substring.
    return any(re.search(r'(?<![\w-])'+re.escape(NAME)+r'(?![\w-])',line) for line in text.splitlines())


def codex_entry(spec,cwd,token):
    q=cli_call(spec,['mcp','get',NAME,'--json'],cwd,token)
    if q.returncode==0 and q.stdout.strip():
        try:
            v=json.loads(q.stdout); tr=v.get('transport',v)
            return tr.get('url')==URL and tr.get('bearer_token_env_var')==TOKEN_ENV and v.get('enabled',True) is not False
        except (ValueError,AttributeError): pass
    # Older CLI/Android wrappers sometimes return plain text or empty JSON.
    q=cli_call(spec,['mcp','get',NAME],cwd,token)
    text=q.stdout
    return q.returncode==0 and URL in text and TOKEN_ENV in text and not re.search(r'enabled\s*[:=]\s*false|status\s*[:=]\s*disabled',text,re.I)


def setup(root,cfg,cwd):
    """Register globally once; no changes to project files or old bridge."""
    if (root/'mcp-owner.json').exists(): raise RuntimeError('Спочатку mcp unlink')
    old=settings(root); path=agy_config(); data=read_json(path); entries=servers(data)
    token=old.get('token') or secrets.token_urlsafe(32)
    if not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}',token): raise RuntimeError('Некоректний приватний MCP token.')
    if path.is_symlink(): raise RuntimeError('Глобальний MCP JSON є symlink; не змінюємо його.')
    if NAME in entries and not valid_agy(entries[NAME],token): raise RuntimeError(f'Конфлікт наявного глобального {NAME}; не перезаписуємо.')
    if NAME in servers(read_json(project_config(cwd))): raise RuntimeError(f'Проєкт містить власний {NAME}; усунь конфлікт вручну.')
    spec=cfg['agents']['codex']
    listing=cli_call(spec,['mcp','list'],cwd,token)
    if listing.returncode or not listing.stdout.strip(): raise RuntimeError('codex mcp list: помилка або порожній вивід; перевір команду окремо.')
    if named_listing(listing.stdout) and not codex_entry(spec,cwd,token): raise RuntimeError(f'Конфлікт Codex {NAME}; не перезаписуємо.')
    # Retain token before side effects, so retry after partial setup is safe.
    atomic_json(root/'mcp-v4.json',{'token':token,'configured':False})
    if not named_listing(listing.stdout):
        h=cli_call(spec,['mcp','add','--help'],cwd,token)
        if h.returncode or '--bearer-token-env-var' not in h.stdout+h.stderr: raise RuntimeError('Codex не підтвердив --bearer-token-env-var.')
        q=cli_call(spec,['mcp','add',NAME,'--url',URL,'--bearer-token-env-var',TOKEN_ENV],cwd,token)
        if q.returncode: raise RuntimeError('Codex MCP add не виконано. Перевір codex mcp add --help.')
    if not codex_entry(spec,cwd,token): raise RuntimeError('Codex MCP get не підтвердив адресу та змінну авторизації.')
    if NAME not in entries:
        if path.exists():
            backup=root/'agy-mcp-before-v4.json'
            if not backup.exists():
                # Preserve original bytes, even an empty file.
                fd=os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as f: f.write(path.read_bytes())
        data.setdefault('mcpServers',{})[NAME]=agy_entry(token)
        atomic_json(path,data)
    q=cli_call(cfg['agents']['agy'],['mcp','list'],cwd,token)
    if q.returncode or not named_listing(q.stdout):
        raise RuntimeError(f'agy mcp list не бачить {NAME}. Перевір шлях {path} та agy mcp list. Токен і запис збережено для повторного setup.')
    atomic_json(root/'mcp-v4.json',{'token':token,'configured':True})
    print('MCP ai-termux зареєстровано в обох CLI. Універсальний міст, без прив’язки до одного проєкту.')


def port_busy():
    try:
        with socket.create_connection(('127.0.0.1',PORT),timeout=.3): return True
    except OSError: return False


def rpc(token,method,params=None,ident=1,version=None,timeout=5):
    conn=http.client.HTTPConnection('127.0.0.1',PORT,timeout=timeout)
    headers={'Authorization':'Bearer '+token,'Content-Type':'application/json','Accept':'application/json, text/event-stream'}
    if version: headers['MCP-Protocol-Version']=version
    body={'jsonrpc':'2.0','method':method,'params':params or {}}
    if ident is not None: body['id']=ident
    try:
        conn.request('POST','/mcp',body=json.dumps(body),headers=headers)
        r=conn.getresponse()
        if ident is None:
            if r.status!=202: raise RuntimeError(f'MCP notification HTTP {r.status}')
            return {}
        if r.status!=200: raise RuntimeError(f'MCP HTTP {r.status}')
        raw=r.read(2*1024*1024+1)
        if not raw or len(raw)>2*1024*1024: raise RuntimeError('MCP: порожня або надмірна відповідь.')
        try: value=json.loads(raw)
        except ValueError: raise RuntimeError('MCP: відповідь не JSON.') from None
        if not isinstance(value,dict) or value.get('id')!=ident or not isinstance(value.get('result'),dict): raise RuntimeError('MCP: неправильна JSON-RPC відповідь.')
        return value['result']
    finally: conn.close()


def verify(token,cwd,execute=False,safe=False,binding=None):
    info=rpc(token,'initialize',{'protocolVersion':'2025-03-26','capabilities':{},'clientInfo':{'name':'ai-orchestrator','version':__version__}})
    if info.get('serverInfo',{}).get('name')!=NAME: raise RuntimeError('Неочікуваний MCP сервер')
    version=info.get('protocolVersion'); rpc(token,'notifications/initialized',ident=None,version=version)
    names=[t['name'] for t in rpc(token,'tools/list',ident=2,version=version).get('tools',[]) if isinstance(t,dict) and 'name' in t]
    expected={'git_status','project_info'}
    if not safe: expected.update(('termux_command','gh','command_status','command_cancel'))
    if not expected.issubset(names) or safe and set(names)!=expected: raise RuntimeError('Неправильний список інструментів MCP')
    info=rpc(token,'tools/call',{'name':'project_info','arguments':{'run_id':binding} if binding else {}},3,version)
    if info.get('isError') or not same_path(json.loads(info['content'][0]['text'])['project'],cwd): raise RuntimeError('MCP: сервер обслуговує інший проєкт.')
    if execute:
        for name,args in [('termux_command',{'command':'printf MCP_OK','timeout':10}),('git_status',{})]:
            if binding: args['run_id']=binding
            r=rpc(token,'tools/call',{'name':name,'arguments':args},4,version,timeout=15)
            if r.get('isError'): raise RuntimeError(f'MCP test {name} failed; перевір доступ до проєкту.')
            if name=='termux_command' and json.loads(r['content'][0]['text']).get('stdout')!='MCP_OK': raise RuntimeError('MCP shell returned unexpected output')
        import shutil
        if shutil.which('gh'):
            r=rpc(token,'tools/call',{'name':'gh','arguments':dict(args=['--version'],timeout=10,**({'run_id':binding} if binding else {}))},5,version,timeout=15)
            if r.get('isError'): raise RuntimeError('MCP gh --version failed')
        print('MCP self-test: shell OK | Git OK | gh '+('OK' if shutil.which('gh') else 'не встановлено (пропущено)'),flush=True)
    return names


class BridgeEnv(dict):
    # The subprocess inherits only dict keys. Audit records stay in the supervisor.
    def __init__(self,token):
        super().__init__({TOKEN_ENV:token})
        self.operations=[]


@contextlib.contextmanager
def managed(root,cfg,cwd,full=True,required=False,execute=False,*,ledger=None,agent=None):
    """A runtime-owned listener. agy uses the exclusive registered endpoint."""
    from .mcp_server import Tools, Server
    from .engine import say
    data=settings(root)
    dynamic=agent=='codex' and cfg['agents']['codex']['command']==['codex']
    # A configured static client can connect even when auto-start is off.
    # A custom adapter with no registration and no bridge needs no shared port.
    standalone=(agent in cfg['agents'] and not cfg['bridge']['auto_start'] and
                not data.get('configured') and not required and
                Path(cfg['agents'][agent]['command'][0]).name not in ('agy','codex'))
    if not dynamic and not standalone and port_busy(): raise RuntimeError(f'Порт MCP {PORT} зайнятий')
    if not cfg['bridge']['auto_start'] or not (data.get('configured') or dynamic):
        if required: raise RuntimeError('Перевірте ai-agent mcp setup та bridge.auto_start')
        yield {}
        return
    if NAME in servers(read_json(project_config(cwd))): raise RuntimeError('Конфлікт MCP проєкту')
    if dynamic:
        token=secrets.token_urlsafe(32)
    else:
        token=data['token']
        if not valid_agy(servers(read_json(agy_config())).get(NAME),token):
            raise RuntimeError('Змінилася реєстрація agy')
        if not codex_entry(cfg['agents']['codex'],cwd,token):
            raise RuntimeError('Змінилася реєстрація Codex')
    bridge=BridgeEnv(token)
    from .state import private_dir,lock
    shared=not dynamic and cfg['agents']['agy']['command']==['agy'] and (agent=='agy' or execute)
    bridge.binding=secrets.token_hex(16) if shared else None
    bridge.profile=cfg.get('inspection') if dynamic and not full else None
    tools=Tools(cwd,not full and not bridge.profile,ledger=ledger,binding=bridge.binding,
                profile=bridge.profile or 'full')
    lease=lock(private_dir(lease_dir())) if not dynamic else contextlib.nullcontext()
    bridge.operations=tools.operations
    with lease, Server(0 if dynamic else PORT,token,tools) as server:
        if dynamic: bridge.url=f'http://127.0.0.1:{server.server_port}/mcp'
        thread=threading.Thread(target=server.serve_forever,args=(.1,),daemon=True)
        thread.start()
        try:
            if not dynamic:
                verify(token,cwd,execute,not full,bridge.binding)
                tools.operations.clear()
            say('MCP ai-termux READY')
            yield bridge
        finally:
            tools.revoked=True
            server.shutdown()
            thread.join(3)
            # Stop accepting new calls. Drain existing jobs before handing over the tree.
            try:
                if ledger and tools.worker and not tools.transferable:
                    from .state import State
                    from .engine import requested
                    with contextlib.closing(State(root)) as db:
                        while tools.worker.is_alive() and not requested(db,ledger.task):
                            tools.worker.join(.5)
            finally:
                if not tools.transferable: tools.close()
