"""Optional frontend. Importing this module does not import Textual."""
import os
import sys
from pathlib import Path


def launch(root, cfg):
    if (not sys.stdin.isatty() or not sys.stdout.isatty() or
            os.getenv('TERM')=='dumb' or cfg['ui']['mode']=='plain'):
        print('Потрібен інтерактивний термінал. Спробуйте ai-agent --classic.', file=sys.stderr)
        return 2
    python = root/'tui-venv/bin/python'
    if python.is_file() and Path(sys.prefix).resolve() != python.parents[1].resolve():
        source = Path(__file__).resolve().parents[2]
        code = 'import sys;sys.path.insert(0,sys.argv.pop(1));from orchestrator.cli import main;sys.exit(main())'
        os.execv(python,[str(python),'-I','-B','-c',code,str(source),'tui'])
    try:
        from .app import Center
    except ImportError:
        print('Textual недоступний. Див. README.md або ai-agent --classic.', file=sys.stderr)
        return 2
    Center(root, cfg).run()
    return 0
