"""Read-only quota probe, based on documented /usage envelope in AgentBridge."""
import datetime as dt
import json
import math
import re
import time


# Only the known INFO startup diagnostic, never arbitrary ERROR lines.
_AGY_STARTUP = re.compile(r'ERROR: logging before google\.Init(?:: I\d{4} \d{2}:\d{2}:\d{2}\.\d+\s+\d+ server_zerog\.go:\d+\] Initialized Android local timezone to [A-Za-z0-9_+./-]+)?')


def strip_agy_startup(text):
    return ''.join(line for line in text.splitlines(keepends=True)
                   if not _AGY_STARTUP.fullmatch(line.strip()))


def timestamp(value):
    try:
        if isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value):
            result = float(value)/1000 if value>1e11 else float(value)
            return result if result>0 else None
        if isinstance(value,str):
            d=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
            if d.tzinfo is not None:
                result=d.timestamp()
                return result if result>0 else None
    except (ValueError,OverflowError): pass
    return None


def parse_usage(raw, family=None):
    if isinstance(raw,str):
        raw=strip_agy_startup(raw)
    data=json.loads(raw) if isinstance(raw,str) else raw
    if not isinstance(data,dict): return []
    if 'command' in data or 'status' in data:
        cmd=data.get('command')
        if data.get('status')!='SUCCESS' or data.get('num_turns',0)!=0 or not isinstance(cmd,dict) or not isinstance(cmd.get('name','usage'),str) or cmd.get('name','usage').strip('/').lower() not in ('usage','quota'): return []
        data=cmd.get('data')
    if not isinstance(data,dict) or not isinstance(data.get('groups'),list): return []
    result=[]
    for group in data['groups']:
        if not isinstance(group,dict) or not isinstance(group.get('name'),str) or not isinstance(group.get('buckets'),list): continue
        name=group['name']; windows={}
        if family and name.casefold()!=family.casefold(): continue
        for b in group['buckets']:
            if not isinstance(b,dict): continue
            w=b.get('window'); f=b.get('remaining_fraction')
            if b.get('disabled') is True and w in ('weekly','5h'):
                windows[w]={'remaining':None,'reset':None,'disabled':True}
                continue
            if w not in ('5h','weekly') or type(f) not in (int,float) or not 0<=f<=1: continue
            windows[w]={'remaining':f,'reset':timestamp(b.get('reset_time'))}
        if set(windows)=={'5h','weekly'}: result.append((name,windows))
    return result


def blocked_until(groups, now=None):
    """Only infer a block with explicit selected family (or every reported group blocked)."""
    now=time.time() if now is None else now
    if not groups: return None
    deadlines=[]
    for _,windows in groups:
        blocked=[v for v in windows.values() if v['remaining']==0]
        if not blocked or any(v['reset'] is None or v['reset']<=now for v in blocked): return None
        deadlines.append(max(v['reset'] for v in blocked))
    return min(deadlines)


def parse_usage_table(raw):
    """Read the documented/displayed English agy usage table conservatively.
    Percentages are rounded display observations, not routing evidence.
    A malformed or incomplete group is rejected rather than guessed.
    """
    lines = [x.strip() for x in strip_agy_startup(raw).splitlines() if x.strip()]
    if not lines or lines[0] != 'Quota:':
        raise ValueError('Unknown agy quota table')
    groups = {}
    pattern = re.compile(r'(Gemini Models|Claude and GPT models)\s+(Weekly|Five Hour) Limit Remaining\s+(disabled|\d{1,3}%)(?:\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s+(EET|EEST|UTC|GMT|MSK))?')
    offsets = {'EET': 2, 'EEST': 3, 'UTC': 0, 'GMT': 0, 'MSK': 3}
    for line in lines[1:]:
        m = pattern.fullmatch(line)
        if not m:
            raise ValueError('Unknown agy quota row')
        family, name, value, date, zone = m.groups()
        window = 'weekly' if name == 'Weekly' else '5h'
        buckets = groups.setdefault(family, {})
        if window in buckets:
            raise ValueError('Duplicate agy quota row')
        b = {'window': window}
        if value == 'disabled':
            b['disabled'] = True
        else:
            n = int(value[:-1])
            if n > 100:
                raise ValueError('Invalid agy quota percentage')
            b['remaining_fraction'] = n / 100
            if date:
                reset = dt.datetime.strptime(date, '%Y-%m-%d %H:%M').replace(tzinfo=dt.timezone(dt.timedelta(hours=offsets[zone])))
                b['reset_time'] = reset.isoformat()
        buckets[window] = b
    if not groups or any(set(b) != {'weekly', '5h'} for b in groups.values()):
        raise ValueError('Incomplete agy quota table')
    return {'groups': [{'name': f, 'buckets': list(b.values())} for f, b in groups.items()]}
