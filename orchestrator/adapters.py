import dataclasses
import datetime as dt
import json
import re
from pathlib import Path
from .quota import timestamp, strip_agy_startup
from .events import Stream, clean, normalize

QUOTA = re.compile(r'usage_limit_reached|insufficient_quota|quota_exceeded|individual quota reached|(?:usage|weekly|daily|monthly|credit|token)\s+(?:limit|quota)\s+(?:reached|exceeded|exhausted)|(?:hit|reached|exceeded)\s+(?:your\s+|the\s+)?(?:usage|token|weekly|daily)\s+limit|quota\s+(?:has been\s+)?(?:exceeded|exhausted|reached)|out of (?:credits|quota)|(?:usage|quota) limit',re.I)
RATE = re.compile(r'rate_limit_exceeded|rate.limit(?:ed| exceeded| reached| error)|too many requests|(?:HTTP|status(?: code)?)\s*[:=]?\s*429\b',re.I)
COMPACTION = re.compile(r'(?:failed to (?:compact|summarize) (?:the )?context|context compaction failed|error running remote compact task|failed to compact conversation|error (?:during|while) (?:remote )?compact(?:ion|ing)|context_length_exceeded|maximum context length)',re.I)
AUTH = re.compile(r'unauthenticated|authentication required|invalid api key|not logged in|sign in to|\b(?:HTTP|status(?: code)?)\s*[:=]?\s*401\b',re.I)
RESET = re.compile(r'(?:reset(?:s|_at| at)?|retry[_ ]after)\s*[\"\':= ]+\s*(\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d))',re.I)
SESSION = re.compile(r'^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$')

@dataclasses.dataclass(frozen=True)
class ProviderError:
    provider: str
    error_type: str
    error_source: str
    event_sequence: int
    terminal_status: str
    confidence: str
    reset_at: float | None
    time_quality: str
    next_probe_at: float | None
    retry_after: int | None
    http_status: int | None
    retryable: bool


CLOCK=re.compile(r'\btry again( tomorrow)? at (\d{1,2}):([0-5]\d)(?:\s*(AM|PM))?\b'
                 r'(?:\s*\(?(UTC[+-]\d{2}:?\d{2}|[+-]\d{2}:?\d{2}|UTC|GMT|Z|[A-Za-z_]+/[A-Za-z_]+)\b)?',re.I)


def clock_hint(text,now=None):
    """Resolve civil time, avoiding guessed DST folds or nonexistent times."""
    from zoneinfo import ZoneInfo
    m=CLOCK.search(text)
    if not m: return None,'unknown'
    tomorrow,hour,minute,period,zone=m.groups()
    h=int(hour)
    if period:
        if not 1<=h<=12: return None,'unknown'
        h=h%12+(12 if period.upper()=='PM' else 0)
    if h>=24: return None,'unknown'
    now=now or dt.datetime.now(dt.timezone.utc)
    try:
        if not zone: tz=None
        elif '/' in zone: tz=ZoneInfo(zone)
        elif zone.upper() in ('UTC','GMT','Z'): tz=dt.timezone.utc
        else: tz=dt.datetime.strptime(zone.upper().removeprefix('UTC'),'%z').tzinfo
        local=now.astimezone(tz)
        wall=local.replace(tzinfo=None,hour=h,minute=int(minute),second=0,microsecond=0)
        if tomorrow or wall<=local.replace(tzinfo=None): wall+=dt.timedelta(days=1)
        values=set()
        for fold in (0,1):
            value=wall.replace(tzinfo=tz,fold=fold).timestamp()
            if dt.datetime.fromtimestamp(value,tz).replace(tzinfo=None)==wall: values.add(value)
        if len(values)==1: return values.pop(),'explicit_zone' if zone else 'estimated'
    except (ValueError,KeyError,OverflowError,OSError): pass
    return None,'ambiguous'


def classify(agent,diagnostic):
    if diagnostic.startswith('{'):
        try: data=json.loads(diagnostic)
        except ValueError: data={}
        layers=[data]
        for _ in range(2):
            nested=layers[-1].get('error')
            if not isinstance(nested,dict): break
            layers.append(nested)
        codes={'invalid_api_key':'auth','authentication_failed':'auth','rate_limit_exceeded':'rate_limit',
               'usage_limit_reached':'quota','insufficient_quota':'quota','quota_exceeded':'quota',
               'context_length_exceeded':'context_limit','model_unavailable':'model_unavailable'}
        for layer in reversed(layers):
            for field in ('code','type'):
                kind=codes.get(str(layer.get(field,'')).lower())
                if kind: return kind
        for layer in reversed(layers):
            status=str(layer.get('status_code',layer.get('status')))
            if status=='401': return 'auth'
            if status=='429': return 'rate_limit'
        diagnostic=' '.join(str(v) for layer in layers for k,v in layer.items()
            if k in ('message','error','code','type') and isinstance(v,str))
    if AUTH.search(diagnostic): return 'auth'
    elif re.search(r'model[_ ](?:not[_ ]found|unavailable|not available|not supported)|unknown model|model .*? is unavailable',diagnostic,re.I): return 'model_unavailable'
    elif re.search(r'(?:mcp (?:server|client|startup|handshake).*?(?:failed|error|timeout)|failed to initialize mcp)',diagnostic,re.I): return 'mcp_error'
    elif re.search(r'(?:session|conversation|thread) (?:not found|corrupt|invalid)',diagnostic,re.I): return 'invalid_session'
    elif QUOTA.search(diagnostic): return 'quota'
    elif RATE.search(diagnostic): return 'rate_limit'
    elif re.search('context_length_exceeded|maximum context length',diagnostic,re.I): return 'context_limit'
    elif agent=='codex' and COMPACTION.search(diagnostic): return 'compaction'
    elif re.search(r'network (?:error|unreachable)|connection (?:reset|refused|timed out)|temporary failure in name resolution|HTTP 50[234]|ECONNRESET',diagnostic,re.I): return 'network'
    elif re.search('resource_exhausted',diagnostic,re.I): return 'rate_limit'
    else: return 'error'


@dataclasses.dataclass
class Outcome:
    kind: str = 'error'
    session: str = ''
    response: str = ''
    error: str = ''
    evidence: str = ''
    reset_at: float | None = None
    completed: bool = False
    uncertain: bool = False
    diagnostic: ProviderError | None = None


def build(agent, spec, prompt, session='', full=False):
    prefix=list(spec['command'])
    extra=list(spec.get('extra_args',[]))
    if agent=='codex':
        permissions=['--dangerously-bypass-approvals-and-sandbox'] if full else ['--ask-for-approval','never','--sandbox','read-only']
        if not full and prefix[0]=='codex': extra=['--ignore-user-config']+extra
        return prefix+permissions+['exec','--json']+extra+(['resume',session] if session else [])+['-'], prompt
    if agent=='agy':
        if not full:
            raise ValueError('SAFE agy недоступний: не підтверджено ізоляцію сторонніх MCP')
        permissions=['--dangerously-skip-permissions'] if full else ['--sandbox','--mode','plan']
        # Prompt starts with a fixed header, so cannot be interpreted as an option/slash command.
        return prefix+permissions+extra+['--output-format','stream-json','--disable-slash-commands']+(['--conversation',session] if session else [])+['-p',prompt], None
    raise ValueError(f'Unknown agent: {agent}')


def as_text(x):
    if isinstance(x,str): return x
    return json.dumps(x,ensure_ascii=False) if x is not None else ''


def tail_append(text, value, limit=10000):
    return (text+'\n'+value)[-limit:]


def parse(agent, stdout, stderr, rc, interrupted=False, timed_out=False):
    result=Outcome()
    if agent=='agy':
        stderr=strip_agy_startup(stderr)
    stream=Stream(agent)
    terminal=''; terminal_error=''; errors=''; plain=''
    native=False
    specific=None
    sequence=0
    def envelope(record):
        return as_text({k:record[k] for k in ('error','message','code','type','status','status_code',
            'reset_at','resets_at','retry_after') if k in record})
    for sequence,line in enumerate(stdout,1):
        try: event=json.loads(line)
        except (ValueError,TypeError):
            if agent=='agy' and not strip_agy_startup(line).strip(): continue
            if re.match(r'^(?:error[: ]|fatal:|HTTP [45])',line,re.I): plain=tail_append(plain,line.strip(),4000)
            continue
        if not isinstance(event,dict): continue
        item=normalize(agent,event)
        stream.feed(item)
        native |= bool(item and item.native)
        typ=event.get('type' if agent=='codex' else 'event')
        if typ in ('turn.started','turn.completed','init','thread.started'):
            specific=None
            terminal=terminal_error=errors=''
        if typ=='error':
            detail=envelope(event)
            if classify(agent,detail)!='error': specific=(detail,sequence)
        if agent=='codex':
            typ=event.get('type')
            if typ=='thread.started': result.session=as_text(event.get('thread_id'))
            elif typ=='turn.completed': terminal='success'; terminal_error=''
            elif typ=='turn.failed':
                terminal='error'
                terminal_error=envelope(event)
            elif typ=='error': errors=tail_append(errors,as_text(event.get('message',event.get('error'))))
        else:
            typ=event.get('event')
            if typ=='init': result.session=as_text(event.get('conversation_id'))
            elif typ=='result' or ('status' in event and 'conversation_id' in event and typ is None):
                data=event.get('result',event)
                if not isinstance(data,dict): continue
                result.session=as_text(data.get('conversation_id')) or result.session
                terminal=as_text(data.get('status')).lower()
                terminal_error=envelope(data)
                result.response=as_text(data.get('response'))
            elif typ=='error': errors=tail_append(errors,as_text(event.get('error',event.get('message'))))
    if not SESSION.fullmatch(result.session): result.session=''
    result.response=clean(result.response or stream.response)
    result.evidence=stream.evidence.strip()
    result.uncertain=bool(stream.started)
    if result.uncertain: result.evidence+='\nНемає результату для активного інструмента'
    if interrupted: result.kind='interrupted'; result.error='Interrupted by user'; return result
    if timed_out: result.kind='timeout'; result.error='Process timeout'; return result
    if terminal=='success' and rc==0:
        result.kind='success'
        result.completed=bool(re.search(r'^ORCHESTRATOR_STATUS:\s*DONE\s*$',result.response.strip().splitlines()[-1] if result.response.strip() else ''))
        return result
    # Only diagnostics, never arbitrary agent/tool response, can cause quota failover.
    # A structured failure takes precedence over unrelated warnings and echoed input.
    source='terminal'
    diagnostic=terminal_error
    if classify(agent,diagnostic)=='error':
        if specific:
            diagnostic,sequence=specific
            source='event'
        elif not diagnostic and not errors:
            source='stderr'
            diagnostic='\n'.join(x for x in stderr[-12000:].splitlines()
                if not re.search(r'\b(?:warn(?:ing)?|info|debug|trace)\b',x,re.I))
            if not diagnostic and not terminal: diagnostic=plain
        elif not diagnostic:
            diagnostic,source=errors,'event'
    kind=classify(agent,diagnostic)
    result.uncertain |= native
    result.error=clean(diagnostic[-16000:]) or f'CLI exit={rc}; terminal status={terminal or "missing"}'
    if terminal in ('canceled','interrupted','waiting','invalid','running'):
        result.kind='interrupted' if terminal in ('canceled','interrupted') else 'error'
    elif rc<0 or (rc>=128 and source=='stderr'): result.kind='crash'
    else: result.kind=kind if kind!='error' or rc<128 else 'crash'
    retry=re.search(r'retry[-_ ]after[" :=]+(\d{1,7})\b',diagnostic,re.I)
    delay=int(retry[1]) if retry else None
    now=dt.datetime.now().timestamp()
    if delay: result.reset_at=now+delay
    # Structured Codex usage-limit timestamps may be Unix seconds or milliseconds.
    # Only inspect diagnostic records, never tool results/agent prose.
    for match in re.finditer(r'"?(?:resets_at|reset_at|reset_time)"?\s*[:=]\s*"?(\d{10,13})(?!\d)',diagnostic,re.I):
        candidate=timestamp(int(match.group(1)))
        if candidate and candidate>dt.datetime.now(dt.timezone.utc).timestamp(): result.reset_at=candidate
    match=RESET.search(diagnostic)
    if match:
        try: result.reset_at=dt.datetime.fromisoformat(match.group(1).replace('Z','+00:00')).timestamp()
        except ValueError: pass
    hint,quality=clock_hint(diagnostic)
    if result.reset_at is not None:
        quality='retry_after' if delay and result.reset_at==now+delay else 'timestamp'
        hint=result.reset_at if result.reset_at>now else now+120
    elif hint is not None and quality=='estimated':
        hint=max(now+60,min(hint,now+3600))
    elif quality=='ambiguous': hint=now+900
    category={'quota':'quota_exhausted','auth':'authentication_failed','network':'network_error',
              'rate_limit':'rate_limited','compaction':'compaction_failed','crash':'process_crash',
              'error':'unknown_error'}.get(result.kind,result.kind)
    http=re.search(r'(?:HTTP|status(?:_code)?)[" :=]+([45]\d\d)\b',diagnostic,re.I)
    result.diagnostic=ProviderError(agent,category,source,sequence,terminal,
        'high' if source!='stderr' and re.search(r'\b(?:usage_limit_reached|insufficient_quota|quota_exceeded)\b',diagnostic,re.I)
        else 'heuristic',result.reset_at,quality,hint,delay,int(http[1]) if http else None,
        result.kind in ('network','quota','rate_limit','model_unavailable'))
    return result


def parse_files(agent, folder, rc, interrupted=False, timed_out=False):
    folder=Path(folder)
    with (folder/'stdout.jsonl').open(encoding='utf-8',errors='replace') as f, (folder/'stderr.log').open('rb') as err:
        err.seek(max(0,(folder/'stderr.log').stat().st_size-16000))
        return parse(agent,f,err.read().decode('utf-8','replace'),rc,interrupted,timed_out)


def capabilities(agent,spec):
    """Adapter contract. A custom command does not inherit native isolation."""
    native=spec['command']==[agent]
    codex=agent=='codex'
    safe='supported' if native and codex else 'unsupported' if native else 'unknown'
    return dict(full_access='supported',read_only=safe,mcp_isolation=safe,review=safe,
                native_resume='supported',model_selection='supported',structured_events='supported',
                quota_probe='supported' if not codex else 'unknown',
                dynamic_mcp='supported' if native and codex else 'unknown',
                stdin_prompt='supported' if codex else 'unsupported')


def restricted(agent,spec):
    caps=capabilities(agent,spec)
    return all(caps[k] in ('supported','verified') for k in ('read_only','mcp_isolation','review'))
