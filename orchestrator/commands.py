"""Process group, logging and cancellation owner for runtime commands."""
import json
import os
from pathlib import Path
import secrets
import selectors
import subprocess
import threading
import time

from .events import clean
from .processes import spawn, track, terminate as kill_group

MAX_OUTPUT = 64 * 1024


def result(value, failed=False):
    return {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}], 'isError': failed}


class CommandSupervisor:
    def __init__(self, project, safe=False, audit=None, ledger=None):
        self.ledger=ledger
        self.operations=[]
        self.safe = safe
        self.audit = audit
        self.transferable = False
        self.cancelled = None
        self.jobs = {}
        self.worker = None
        self.job_lock = threading.Lock()
        self.project = Path(project).resolve(strict=True)
        if not self.project.is_dir(): raise ValueError('Project must be a directory')
        self.stop = threading.Event()
        self.guard = threading.Lock()
        self.active = None
        self.serial = threading.Lock()

    def close(self):
        self.stop.set()
        with self.guard:
            if self.active is not None:
                self.record('command_status',state='cancelled')
                kill_group(self.active)
        if self.worker: self.worker.join(timeout=4)

    def record(self, name, **values):
        if self.ledger:
            self.ledger.record(name,values)
            self.operations.append(dict(tool=name,**values))
        if self.audit:
            with self.audit.open('a',encoding='utf-8') as log:
                print(json.dumps(dict(time=time.time(),tool=name,**values)),file=log,flush=True)

    def start_job(self,argv,cwd,timeout,scope="unknown"):
        with self.job_lock:
            if self.stop.is_set() or not self.serial.acquire(False):
                raise ValueError('Команда вже працює або сервер зупинено')
            ident=secrets.token_hex(8)
            job={'id':ident,'state':'running','started':time.time(),'tail':''}
            cancel=threading.Event()
            if len(self.jobs)>=32: self.jobs.pop(next(iter(self.jobs)))
            if self.ledger:
                try: streams=self.ledger.begin(job,argv,timeout,cwd,scope)
                except Exception:
                    self.serial.release()
                    raise
            self.jobs[ident]=(job,cancel)
            def work():
                data={}
                try:
                    data=self.run(argv,cwd,timeout,job,cancel,streams if self.ledger else {})
                    state='cancelled' if cancel.is_set() or self.stop.is_set() else 'timeout' if data['timed_out'] else 'failed' if data['exit_code'] else 'completed'
                    job.update(state=state,exit_code=data['exit_code'])
                    if not self.ledger: job.update(stdout=data['stdout'],stderr=data['stderr'])
                except Exception as exc:
                    job.update(state='uncertain',error=type(exc).__name__)
                finally:
                    job['finished']=time.time()
                    if self.ledger: self.ledger.finish(job,streams)
                    self.record('command_status',id=ident,state=job['state'],exit_code=job.get('exit_code'))
            self.transferable=bool(self.ledger and scope=="history")
            self.worker=threading.Thread(target=work,daemon=not self.transferable)
            self.worker.start()
            return result(dict(id=ident,state=job["state"]))

    def cwd(self, requested='.'):
        if not isinstance(requested, str) or '\0' in requested: raise ValueError('Invalid cwd')
        p = (self.project / requested).resolve(strict=True)
        if not p.is_dir() or not p.is_relative_to(self.project): raise ValueError('cwd must be inside active project')
        return p

    def command_env(self):
        env = os.environ.copy()
        # Do not propagate the internal MCP authentication token to tool commands.
        for k in ('AI_AGENT_MCP_TOKEN','BRIDGE_TOKEN','OPENAI_API_KEY','CODEX_API_KEY','ANTHROPIC_API_KEY','GEMINI_API_KEY','GOOGLE_API_KEY'): env.pop(k, None)
        env['GIT_TERMINAL_PROMPT'] = '0'
        env['GH_PROMPT_DISABLED'] = '1'
        env['GH_PAGER'] = 'cat'
        env['PAGER'] = 'cat'
        # System shell avoids Android 17's problematic direct bash execution.
        if Path('/system/bin/sh').is_file():
            env['SHELL'] = '/system/bin/sh'
            prefix = Path(env.get('PREFIX', '/data/data/com.termux/files/usr'))
            env['PATH'] = str(prefix/'bin') + ':' + env.get('PATH', '')
        return env

    def run(self, argv, cwd, timeout, job=None, cancel=None, streams=None, scope='unknown'):
        # Prevent overlapping mutations from parallel tool calls.
        if job is None and not self.serial.acquire(blocking=False): raise ValueError('Another command is running; retry after it finishes')
        proc = None
        synchronous=job is None
        streams=streams or {}
        try:
            if self.ledger and synchronous:
                job=dict(id=secrets.token_hex(16),started=time.time(),tail='',state='starting')
                streams=self.ledger.begin(job,argv,timeout,cwd,scope)
            with self.guard:
                if self.stop.is_set(): raise ValueError('Server is stopping')
                proc = spawn(argv, cwd=cwd, env=self.command_env(), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        locks=self.ledger.locks if self.ledger else ())
                track(proc)
                if self.ledger and job is not None: self.ledger.process(job,proc.pid)
                self.active = proc
            buffers = {'stdout': bytearray(), 'stderr': bytearray()}
            counts = {'stdout': 0, 'stderr': 0}
            deadline = time.monotonic() + timeout
            timed_out = False
            next_check=0
            with selectors.DefaultSelector() as sel:
                for name in buffers: sel.register(getattr(proc, name), selectors.EVENT_READ, name)
                while sel.get_map() or proc.poll() is None:
                    if self.cancelled and time.monotonic()>=next_check:
                        if self.cancelled(): self.stop.set()
                        next_check=time.monotonic()+.5
                    if self.stop.is_set() or (cancel and cancel.is_set()) or time.monotonic() >= deadline:
                        timed_out = not (self.stop.is_set() or (cancel is not None and cancel.is_set()))
                        kill_group(proc)
                        break
                    for key, _ in sel.select(.1):
                        chunk = os.read(key.fileobj.fileno(), 16384)
                        if not chunk: sel.unregister(key.fileobj); continue
                        name = key.data; counts[name] += len(chunk)
                        if streams:
                            streams[name].feed(chunk)
                        elif job is not None:
                            job['tail']=clean((job['tail']+chunk.decode('utf-8','replace'))[-4096:])
                        room = MAX_OUTPUT - len(buffers[name])
                        if room > 0: buffers[name].extend(chunk[:room])
            proc.wait(timeout=3)
            if synchronous and job:
                job.update(state='cancelled' if self.stop.is_set() else 'timeout' if timed_out else 'failed' if proc.returncode else 'completed',
                           exit_code=proc.returncode)
            return {'id':job['id'] if job else None,'exit_code': proc.returncode, 'timed_out': timed_out, 'cwd': str(cwd),
                    **{k: clean(v.decode('utf-8', 'replace')) for k, v in buffers.items()},
                    'truncated': {k: counts[k] > len(v) for k, v in buffers.items()}}
        finally:
            if proc is not None:
                # No background jobs survive a completed MCP tool call by design.
                kill_group(proc)
                proc.stdout.close(); proc.stderr.close()
            with self.guard: self.active = None
            try:
                if synchronous and streams:
                    if job['state']=='starting': job['state']='uncertain' if proc else 'failed'
                    job['finished']=time.time()
                    self.ledger.finish(job,streams)
            finally:
                self.serial.release()
