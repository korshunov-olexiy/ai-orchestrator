"""Build identity and local CLI observations. No assertion about remote identity."""
import hashlib
import json
import os
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from . import __version__


def sha(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(262144),b''): h.update(chunk)
    return h.hexdigest()


def fingerprint(root):
    h=hashlib.sha256()
    for path in [root/'config.example.json',*sorted((root/'orchestrator').rglob('*.py'))]:
        h.update(path.relative_to(root).as_posix().encode()+b'\0'+bytes.fromhex(sha(path)))
    return h.hexdigest()


BUILD=fingerprint(Path(__file__).resolve().parents[1])


@lru_cache(maxsize=8)
def identify(path,stamp,probe):
    value=sha(path)
    version=None
    if probe:
        p=subprocess.run([str(path),'--version'],stdin=subprocess.DEVNULL,capture_output=True,
                         cwd=Path.home(),timeout=10)
        match=re.search(rb'\b\d+\.\d+\.\d+\b',p.stdout+p.stderr)
        if match and not p.returncode: version=match[0].decode()
    return value,version


def observe(agent,spec,cwd,standard,root=None):
    from .engine import env_for
    from .events import clean
    env=env_for(spec)
    command=spec['command']
    test=any(k.startswith('MOCK_') for k in env) or env.get('AI_ORCHESTRATOR_TEST')=='1' or any(
        Path(x).name=='mock_agent.py' for x in command)
    executable=os.path.expanduser(command[0])
    found=shutil.which(executable,path=env.get('PATH'))
    path=(Path(cwd)/found).resolve() if found else None
    digest=version=None
    if path:
        try:
            st=path.stat()
            digest,version=identify(path,(st.st_dev,st.st_ino,st.st_ctime_ns,st.st_size),standard and not test)
        except (OSError,subprocess.SubprocessError): pass
    origin='integration_mock' if test else 'unknown'
    if root and standard and not test and digest and version:
        from .mcp import private_registration
        try: pin=private_registration(root/'cli-pins.json').get(agent)
        except (ValueError,OSError,RuntimeError,AttributeError): pin=None
        if pin==dict(executable=str(path),sha256=digest,cli_version=version):
            origin='local_cli'
    return dict(origin=origin,controlled_test=test,standard=standard,provider=agent,command=clean(executable),
                argv_digest=hashlib.sha256(json.dumps(command).encode()).hexdigest(),
                executable=clean(str(path)) if path else None,cli_version=version,sha256=digest,
                build=BUILD,version=__version__)


def pin(root,cfg):
    """Explicit local baseline of launcher bytes, not provider authentication."""
    from . import failover,mcp
    from .state import lock
    with lock(root):
        pins={}
        for agent,spec in cfg['agents'].items():
            if not failover.standard(spec,agent): raise RuntimeError('Потрібні штатні команди CLI')
            row=observe(agent,spec,Path.home(),True)
            if (row['controlled_test'] or not row['sha256'] or not row['cli_version']
                    or not Path(row['executable']).is_relative_to(Path.home().parent)):
                raise RuntimeError('Не підтверджено локальний launcher')
            pins[agent]={k:row[k] for k in ('executable','sha256','cli_version')}
        mcp.atomic_json(root/'cli-pins.json',pins)
    return pins
