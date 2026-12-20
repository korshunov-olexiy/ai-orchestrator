"""Built-in MCP server. Local HTTP (managed) and stdio (explicit standalone).
Requires Python 3.10+, no dependencies. Full-access tool server, not a sandbox.
"""
import argparse
from .events import clean
from .tools import inspect_files
import hmac
import http.server
import json

import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import __version__

MAX_REQUEST = 256 * 1024
MAX_TIMEOUT = 7200
PROTOCOLS = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')


def schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


COMMON = {'cwd': {'type': 'string', 'description': 'Optional existing directory inside the current project; relative to project root.'},
          'timeout': {'type': 'integer', 'minimum': 1, 'maximum': MAX_TIMEOUT, 'default': 120}}
TOOLS = [
    {'name': 'termux_command', 'description': 'Execute a shell command in the active trusted project using Termux. Full user permissions; commands can modify files. Never pass secrets or perform destructive/external operations unless authorized.', 'inputSchema': schema({'command': {'type': 'string'}, 'background': {'type':'boolean','description':'Return job ID immediately. Poll command_status until complete before ending the turn.'}, **COMMON}, ['command'])},
    {'name': 'gh', 'description': 'Run GitHub CLI using existing local authentication. Pass arguments without gh, as an array. No shell parsing. Use read-only commands unless user authorized changes to GitHub.', 'inputSchema': schema({'args': {'type': 'array', 'items': {'type': 'string'}}, **COMMON}, ['args'])},
    {'name': 'git_status', 'description': 'Show Git branch and working-tree status in the active project.', 'inputSchema': schema({}), 'annotations': {'readOnlyHint': True}},
    {'name': 'project_info', 'description': 'Show active project path and available local executables; never return credentials or environment values.', 'inputSchema': schema({}), 'annotations': {'readOnlyHint': True}},
]


for name,description in [('command_status','Read command state and bounded output tail'),('command_cancel','Cancel a running command group')]:
    TOOLS.append({'name':name,'description':description,'inputSchema':schema({'id':{'type':'string'}},['id'])})
TEXT={'type':'string'}
OFFSET={'type':'integer','minimum':0}
for name,params,required in [
    ('project_search',{'query':TEXT},['query']),('symbol_search',{'query':TEXT},['query']),
    ('verification_results',{},()),('artifact_info',{},()),
    ('git_diff',{},()),('git_log',{'background':{'type':'boolean'}},()),('project_tree',{'offset':OFFSET},()),
    ('list_files',{'query':TEXT,'offset':OFFSET,'extension':TEXT},()),
    ('read_file',{'path':TEXT,'offset':OFFSET},['path']),
    ('search_files',{'query':TEXT,'offset':OFFSET,'extension':TEXT},['query']),
    ('command_start',{'command':TEXT,**COMMON},['command']),
    ('command_output',{'id':TEXT,'offset':OFFSET,'stream':TEXT},['id']),
    ('memory_search',{'query':TEXT},['query']),('checkpoint_save',{},())]:
    TOOLS.append({'name':name,'description':name.replace('_',' ')+' in the current project',
                  'inputSchema':schema(params,required)})
READ_ONLY = [t for t in TOOLS if t['name'] in ('git_status','project_info')]


from .commands import CommandSupervisor, result, MAX_OUTPUT

INSPECTION = {'project_info','git_status','git_log','read_file','list_files','project_tree',
              'search_files','memory_search','verification_results','artifact_info'}


class Tools(CommandSupervisor):
    def __init__(self,project,safe=False,audit=None,ledger=None,profile='full',binding=None):
        super().__init__(project,safe,audit,ledger)
        if profile not in ('safe','inspect','review','full'): raise ValueError('profile')
        self.safe = safe or profile!='full'
        self.profile=profile
        self.binding=binding
        self.revoked=False
        st=self.project.stat()
        self.root_id=(st.st_dev,st.st_ino)
        internal={'project_search','symbol_search','memory_search','checkpoint_save','verification_results','artifact_info'}
        self.available=[t for t in TOOLS if ledger or t['name'] not in internal]
        if safe or profile=='safe': self.available=READ_ONLY
        elif self.safe:
            self.available=[dict(t,annotations={'readOnlyHint':True,'openWorldHint':False})
                            for t in self.available if t['name'] in INSPECTION]
        if binding:
            import copy
            self.available=copy.deepcopy(self.available)
            for t in self.available:
                spec=t['inputSchema']
                spec['properties']['run_id']=TEXT
                spec['required']=[*spec['required'],'run_id']

    def call(self,name,args):
        # A rejected stale client cannot contribute evidence to this run.
        if self.revoked or (self.binding and (not isinstance(args,dict) or args.get('run_id')!=self.binding)):
            return result({'error':'Інший запуск MCP'},True)
        answer=self.execute(name,args)
        if name in [t['name'] for t in self.available]:
            data=json.loads(answer['content'][0]['text'])
            summary={}
            if self.ledger and isinstance(args,dict) and name in ('termux_command','command_start','gh'):
                command=args.get('command') or args.get('args')
                if command: summary['command']=clean(str(command))[:512]
            self.record(name,failed=answer['isError'],exit_code=data.get('exit_code'),id=data.get('id'),state=data.get('state'),**summary)
        return answer

    def execute(self, name, args):
        try:
            if not isinstance(args, dict): raise ValueError('arguments must be an object')
            st=self.project.lstat()
            if (st.st_dev,st.st_ino)!=self.root_id: raise ValueError('Корінь проєкту змінився')
            if self.revoked or self.binding and args.get('run_id')!=self.binding:
                raise ValueError('Інший запуск MCP')
            tool = next((t for t in self.available if t['name'] == name), None)
            if tool is None: raise ValueError('Unknown tool')
            spec = tool['inputSchema']
            for key,value in args.items():
                if spec['properties'].get(key,{}).get('type')=='string' and not isinstance(value,str):
                    raise ValueError('Очікується рядок')
            if set(args) - set(spec['properties']) or not set(spec['required']) <= set(args): raise ValueError('Invalid tool arguments')
            if name in ('project_tree','read_file','search_files','list_files'):
                return result(inspect_files(self.project,name,args,self.ledger.config.get('exclude',()) if self.ledger else ()))
            if name in ('project_search','symbol_search'):
                from .knowledge import search
                with self.ledger.open() as db:
                    return result({'items':search(db,self.ledger.project,self.project,args['query'],
                                                  self.ledger.config,name=='symbol_search')})
            if name=='git_status' and self.profile in ('review','inspect') and self.ledger:
                return result(self.ledger.changes())
            if name in ('verification_results','artifact_info'):
                return result(self.ledger.results(name))
            if name=='checkpoint_save': return result(self.ledger.save(self.project))
            if name=='memory_search': return result(self.ledger.memory(args['query']))
            if name in ('git_log','git_diff'):
                cmd=['log','--no-show-signature','-20','--format=%h %s'] if name=='git_log' else ['diff','--no-ext-diff','--no-textconv']
                argv=['git','--no-pager','--no-optional-locks','-c','core.fsmonitor=false',*cmd]
                if args.get('background') is True:
                    if self.safe or not self.ledger: raise ValueError('Потрібен FULL runtime')
                    return self.start_job(argv,self.project,30,'history')
                data=self.run(argv,self.project,30,scope='read-only')
                return result(data,bool(data['exit_code']))
            if name=='command_start':
                name='termux_command'
                args=args|{'background':True}
            if name in ('command_status','command_cancel','command_output'):
                key=args['id']
                if not isinstance(key,str): raise ValueError('ID')
                if key in self.jobs:
                    job,cancel=self.jobs[key]
                    if name=='command_cancel' and job['state']=='running':
                        cancel.set()
                        self.worker.join(timeout=4)
                elif self.ledger: job=self.ledger.get(key)
                else: raise ValueError('Невідомий ID')
                if name=='command_output':
                    stream=args.get('stream','stdout')
                    pos=args.get('offset',0)
                    if stream not in ('stdout','stderr') or type(pos) is not int or pos<0: raise ValueError('cursor')
                    if self.ledger: return result(self.ledger.output(key,stream,pos))
                    chunk=job.get(stream,'')[pos:pos+8192]
                    return result(dict(state=job['state'],text=chunk,next=pos+len(chunk)))
                return result({k:v for k,v in job.items() if k not in ('stdout','stderr','command')},
                              job['state'] in ('timeout','failed','cancelled','uncertain'))
            if name == 'project_info':
                return result({'project': str(self.project), 'python': sys.version.split()[0], 'git': shutil.which('git'), 'gh': shutil.which('gh'), 'shell': '/system/bin/sh' if Path('/system/bin/sh').is_file() else '/bin/sh'})
            cwd = self.cwd(args.get('cwd', '.'))
            timeout = args.get('timeout', 120)
            background=args.get('background',False)
            if type(background) is not bool: raise ValueError('background must be boolean')
            if type(timeout) is not int or not 1 <= timeout <= (MAX_TIMEOUT if background else 600): raise ValueError('Некоректний timeout')
            if name == 'termux_command':
                command = args['command']
                if not isinstance(command, str) or not command.strip() or '\0' in command or len(command) > 32768: raise ValueError('Invalid command')
                shell = '/system/bin/sh' if Path('/system/bin/sh').is_file() else '/bin/sh'
                argv = [shell, '-c', command]
                if background: return self.start_job(argv,cwd,timeout)
            elif name == 'gh':
                values = args['args']
                if not isinstance(values, list) or not values or len(values) > 128 or not all(isinstance(v, str) and '\0' not in v and len(v) <= 32768 for v in values): raise ValueError('Invalid gh args')
                exe = shutil.which('gh')
                if not exe: raise ValueError('gh not installed')
                # Never expose GitHub authentication tokens via this dedicated tool.
                if ('auth' in values and 'token' in values) or any(v.startswith('--show-token') for v in values): raise ValueError('Credential display is not supported')
                argv = [exe, *values]
            else:
                exe = shutil.which('git')
                if not exe: raise ValueError('git not installed')
                argv = [exe,'--no-optional-locks','-c','core.fsmonitor=false','status','--short','--branch','--ignore-submodules=all']
                if self.safe:
                    # Avoid worktree filters / external commands from repository config.
                    argv=[exe,'--no-optional-locks','-c','core.fsmonitor=false','symbolic-ref','--short','HEAD']
            data = self.run(argv,cwd,timeout,scope='read-only' if name=='git_status' else 'unknown')
            return result(data, data['exit_code'] != 0 or data['timed_out'])
        except (ValueError,TypeError,OSError,subprocess.SubprocessError) as exc:
            return result({'error': str(exc)}, True)


def dispatch(tools, message):
    def error(code, text, ident=None): return {'jsonrpc': '2.0', 'id': ident, 'error': {'code': code, 'message': text}}
    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0' or not isinstance(message.get('method'), str):
        return error(-32600, 'Invalid Request')
    ident = message.get('id'); method = message['method']; params = message.get('params', {})
    if type(ident) not in (int,str,type(None)) or len(str(ident))>256: return error(-32600,'Invalid id')
    if 'id' not in message: return None  # notifications receive no reply
    if not isinstance(params, dict): return error(-32602, 'Invalid params', ident)
    if method == 'initialize':
        version = params.get('protocolVersion')
        data = {'protocolVersion': version if version in PROTOCOLS else PROTOCOLS[-1], 'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': 'ai-termux', 'version': __version__},
                'instructions': 'Read-only project inspection.' if tools.profile in ('inspect','review') else 'Read-only project metadata and Git branch only.' if tools.safe else 'Full-access local tools in the active project. Use termux_command when native shell fails, gh for GitHub. Do not disclose secrets or make external/destructive changes without authorization.'}
    elif method == 'ping': data = {}
    elif method == 'tools/list': data = {'tools': tools.available}
    elif method == 'tools/call': data = tools.call(params.get('name'), params.get('arguments', {}))
    else: return error(-32601, 'Method not found', ident)
    return {'jsonrpc': '2.0', 'id': ident, 'result': data}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    def log_message(self, *args): pass  # never record headers, commands or credentials
    def setup(self):
        super().setup(); self.connection.settimeout(10)
    def send(self, status, value=None, allow=None):
        body = json.dumps(value, ensure_ascii=False).encode() if value is not None else b''
        if len(body)>1024*1024:
            status,body=500,b''
        self.send_response(status)
        if body: self.send_header('Content-Type', 'application/json')
        if allow: self.send_header('Allow', allow)
        if status == 401: self.send_header('WWW-Authenticate', 'Bearer')
        self.send_header('Content-Length', str(len(body))); self.end_headers()
        if body:
            try: self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError): pass
    def authorized(self):
        if self.path != '/mcp': self.send(404); return False
        if any(len(self.headers.get_all(k,[]))>1 for k in ('Host','Origin','Content-Length','Authorization')):
            self.send(400); return False
        if self.headers.get('MCP-Protocol-Version',PROTOCOLS[-1]) not in PROTOCOLS:
            self.send(400); return False
        host = self.headers.get('Host', '')
        port = self.server.server_address[1]
        if host not in (f'127.0.0.1:{port}', f'localhost:{port}'): self.send(403); return False
        origin = self.headers.get('Origin')
        if origin is not None and origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}'): self.send(403); return False
        auth = self.headers.get('Authorization', '')
        if not hmac.compare_digest(auth.encode(), ('Bearer '+self.server.token).encode()): self.send(401); return False
        return True
    def do_GET(self):
        if self.authorized(): self.send(405, allow='POST')  # no standalone SSE stream
    do_DELETE = do_GET
    def do_POST(self):
        if not self.authorized(): return
        if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json': self.send(415); return
        if self.headers.get('Transfer-Encoding'): self.send(400); return
        try: n = int(self.headers.get('Content-Length', '0'))
        except ValueError: self.send(400); return
        if not 0 < n <= MAX_REQUEST: self.send(413); return
        try: msg = json.loads(self.rfile.read(n))
        except (ValueError, OSError, RecursionError): self.send(400, {'jsonrpc':'2.0','id':None,'error':{'code':-32700,'message':'Parse error'}}); return
        answer = dispatch(self.server.tools, msg)
        self.send(202 if answer is None else 200, answer)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    def __init__(self, port, token, tools):
        self.slots=threading.BoundedSemaphore(12)
        self.token = token; self.tools = tools
        super().__init__(('127.0.0.1', port), Handler)


    def process_request(self,request,client_address):
        if not self.slots.acquire(False):
            self.shutdown_request(request)
            return
        try: super().process_request(request,client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self,request,client_address):
        try: super().process_request_thread(request,client_address)
        finally: self.slots.release()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project', required=True); p.add_argument('--transport', choices=['http','stdio'], default='stdio')
    p.add_argument('--port', type=int, default=18766); p.add_argument('--parent', type=int)
    p.add_argument('--safe',action='store_true')
    p.add_argument('--audit',type=Path)
    a = p.parse_args(argv); os.umask(0o077)
    if a.audit:
        from .state import ensure_private
        ensure_private(a.audit)
    tools = Tools(a.project,a.safe,a.audit)
    def stop(*_): raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        if a.transport == 'stdio':
            while True:
                line = sys.stdin.buffer.readline(MAX_REQUEST+1)
                if not line: break
                if len(line)>MAX_REQUEST: raise ValueError('Request too large')
                try: answer = dispatch(tools, json.loads(line))
                except (ValueError,RecursionError): answer = {'jsonrpc':'2.0','id':None,'error':{'code':-32700,'message':'Parse error'}}
                if answer is not None: print(json.dumps(answer, ensure_ascii=False), flush=True)
        else:
            token = os.environ.pop('AI_AGENT_MCP_TOKEN', '')
            if len(token)<32: raise ValueError('Private MCP token required')
            with Server(a.port, token, tools) as server:
                server.timeout = .25
                while not a.parent or os.getppid()==a.parent: server.handle_request()
    except KeyboardInterrupt: pass
    finally: tools.close()
    return 0


if __name__ == '__main__': raise SystemExit(main())
