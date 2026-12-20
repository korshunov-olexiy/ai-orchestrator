"""Fake CLI for offline integration tests; never contacts any service."""
import json, os, sys
from pathlib import Path
agent=sys.argv[1]; args=sys.argv[2:]
mode=os.environ.get('MOCK_'+agent.upper(),'done')
sid={'codex':'12345678-1234-1234-1234-123456789abc','agy':'87654321-4321-4321-4321-cba987654321'}[agent]
if os.environ.get("MOCK_STRESS"):
    import uuid
    sid=str(uuid.uuid5(uuid.NAMESPACE_URL,str(Path.cwd())+agent))
def emit(x): print(json.dumps(x),flush=True)
if '--version' in args:
    print('codex-cli 0.177.3' if agent=='codex' else '1.5.25'); sys.exit(0)
if '--help' in args:
    print('--model --json --print --output-format --conversation --sandbox --mode --disable-slash-commands')
    if agent=='agy': print('usage  Show quota')
    sys.exit(0)
if args==['mcp','list']:
    print('termux-bridge'); sys.exit(0)
if args==['models']:
    print('gemini-4-carbon\tGemini\nclaude-sonnet-5-5\tClaude' if os.environ.get('MOCK_ROUTES') else ''); sys.exit(0)
if args==['-p','/usage','--output-format','json'] or args==['usage','--json']:
    emit(json.loads(os.environ.get('MOCK_ROUTES','{"models":[]}'))); sys.exit(0)
prompt=sys.stdin.read() if agent=='codex' else args[args.index('-p')+1]
if os.getenv('MOCK_PERSISTENT'):
    import re,uuid
    label=re.search(r'persistent-(\w+)-(\d+)',prompt)
    sid=str(uuid.uuid5(uuid.NAMESPACE_URL,label[0]+agent))
    if label[1]=='failover' and agent=='codex': mode='quota'
    if label[1]=='error':
        emit({'event':'result','result':{'status':'ERROR','error':'offline error'}})
        sys.exit(1)
if agent=='codex':
    emit({'type':'thread.started','thread_id':sid})
    if mode=='lost_tool':
        emit({'type':'item.started','item':{'type':'command_execution','id':'x'}})
        emit({'type':'turn.failed','error':'quota exceeded'}); sys.exit(1)
    if mode=='brief':
        import time; time.sleep(1)
    if mode=='crash': os.kill(os.getpid(),9)
    if mode=='invalid_session':
        emit({'type':'turn.failed','error':'session corrupt'}); sys.exit(1)
    if mode=='uncertain' or (mode=='network_once' and 'connection reset' not in prompt):
        if mode=='uncertain': Path('work').write_text('already changed')
        emit({'type':'turn.failed','error':'connection reset'}); sys.exit(1)
    if mode=='quota':
        Path('partial.txt').write_text('preserved',encoding='utf-8')
        emit({'type':'item.completed','item':{'type':'agent_message','text':'Checkpoint: partial.txt created'}})
        emit({'type':'turn.failed','error':{'message':'usage_limit_reached'}}); sys.exit(1)
    if mode=='compact' and 'resume' in args:
        emit({'type':'turn.failed','error':{'message':'error running remote compact task'}}); sys.exit(1)
    if mode=='error': emit({'type':'turn.failed','error':{'message':'Permission denied'}}); sys.exit(1)
    if mode=='missing': sys.exit(0)
    if mode=='sleep':
        import time; time.sleep(60)
    emit({'type':'item.completed','item':{'type':'agent_message','text':(('REVIEW: REVISE' if mode=='revise' else 'REVIEW: PASS')+'\n' if 'REVIEW: PASS' in prompt else '')+'Complete\nORCHESTRATOR_STATUS: '+('CONTINUE' if mode=='review' else 'DONE')}})
    emit({'type':'turn.completed','usage':{}})
else:
    emit({'event':'init','conversation_id':sid})
    if mode=='reject' and 'gemini-4-carbon' in args:
        emit({'event':'result','result':{'status':'ERROR','error':'model unavailable'}}); sys.exit(1)
    if mode=='quota' or (mode=='gemini_quota' and '--model' in args and args[args.index('--model')+1].startswith('gemini-')):
        emit({'event':'result','result':{'conversation_id':sid,'status':'ERROR','error':'Individual quota reached'}}); sys.exit(1)
    if mode=='check_native':
        assert 'native progress only' in prompt and 'initial requirement' in prompt
    if mode=='check':
        assert Path('partial.txt').read_text()=='preserved'
        assert 'Checkpoint: partial.txt created' in prompt and 'initial requirement' in prompt and 'partial.txt' in prompt
    emit({'event':'result','result':{'conversation_id':sid,'status':'SUCCESS','response':(('REVIEW: REVISE' if mode=='revise' else 'REVIEW: PASS') if 'REVIEW: PASS' in prompt else 'Finished')+'\nORCHESTRATOR_STATUS: DONE'}})
