"""Provide a private, offline codex command for native argv contract tests."""
import os,shlex,sys
from pathlib import Path


def offline(root,cfg):
    path=root/'codex'
    script=Path(__file__).resolve().with_name('mock_agent.py')
    path.write_text('#!'+('/system/bin/sh' if Path('/system/bin/sh').exists() else '/bin/sh')+'\nexec '+shlex.join([sys.executable,str(script),'codex'])+' "$@"\n')
    path.chmod(0o700)
    spec=cfg['agents']['codex']
    spec['command']=['codex']
    spec.setdefault('env',{})['PATH']=str(root)+os.pathsep+os.environ['PATH']
