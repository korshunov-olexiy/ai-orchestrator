"""Provider records -> visible events. Never render tool arguments or raw results."""
import json
from io import StringIO
import re
import time
from dataclasses import dataclass

SECRET = re.compile(
    r'(?i)\b(?:bearer\s+|(?:[\w-]*(?:token|password|passwd|secret|api[_-]?key|authorization))["\x27]?\s*[:=]\s*["\x27]?)(?:bearer\s+)?[^\s",}\x27]+'
    r'|(?:gh[pousr]_|github_pat_|sk-)[\w-]{12,}|https?://[^/\s]+:[^/\s]+@'
    r'|--(?:password|token|secret|api-key)\s+\S+')
ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')

_SECRET_WAIT_WS = re.compile(
    r'(?i)(?:\b(?:bearer|authorization)|--(?:password|token|secret|api-key)'
    r'|(?:[\w-]*(?:token|password|passwd|secret|api[_-]?key|authorization))["\x27]?\s*[:=])\s+$'
)
_PARTIAL_TAIL_HOLD = re.compile(
    r'(?i)(?:\b(?:bearer|authorization)\s*\S*|--(?:password|token|secret|api-key)\s*\S*'
    r'|(?:[\w-]*(?:token|password|passwd|secret|api[_-]?key|authorization))["\x27]?\s*[:=]\s*["\x27]?\S*'
    r'|(?:gh[pousr]_|github_pat_|sk-)[\w-]*|https?://[^\s]*|\x1b[^\n]*)$'
)

OP_TYPES = {
    'read_file': 'read',
    'search_files': 'search',
    'list_files': 'list',
    'git_status': 'git',
    'git_diff': 'git',
    'git_log': 'git',
    'command_execution': 'command',
    'termux_command': 'command',
    'command_start': 'command',
    'verification_results': 'verify',
    'gh': 'github',
    'project_info': 'info',
    'file_change': 'file_change',
}


def terminal(value):
    return ''.join(c for c in ANSI.sub('', str(value)) if c.isprintable() or c in '\n\t')


def clean(value):
    return SECRET.sub('[приховано]', ANSI.sub('', str(value)))


def obj(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Event:
    kind: str
    text: str = ''
    key: str = ''
    event_id: str = ''
    sequence: int | None = None
    code: int | None = None
    job: str = ''
    native: bool = False
    digest: str = ''
    tool_name: str = ''
    operation_type: str = ''
    result: str = ''
    status: str = ''
    file_count: int | None = None


def normalize(agent, e, resumed=False):
    item = _normalize(agent, e, resumed)
    if item is None:
        return None
    raw = obj(e.get('item') or e.get('step_update'))
    kind = raw.get('type') or raw.get('step_type')
    native = kind == 'command_execution' or (
        kind == 'tool'
        and not obj(obj(raw.get('tool_info')).get('parameters')).get('ServerName')
        and raw.get('tool_name') not in ('read_file', 'list_files', 'search_files')
    )
    seq = e.get('sequence_number', e.get('seq'))
    return Event(
        item.kind,
        item.text,
        item.key or str(e.get('message_id', '')),
        str(e.get('event_id') or ''),
        seq if type(seq) is int else None,
        item.code,
        item.job,
        native,
        raw.get('_args_sha256', ''),
        item.tool_name,
        item.operation_type,
        item.result,
        item.status,
        item.file_count,
    )


def _normalize(agent, e, resumed=False):
    typ = e.get('type') if agent == 'codex' else e.get('event')
    if typ in ('thread.started', 'init'):
        return Event('session_resumed' if resumed else 'session_started',
                     str(e.get('thread_id') or e.get('conversation_id') or ''))
    if typ == 'result' or (not typ and 'conversation_id' in e and 'status' in e):
        return Event('assistant_message', str(obj(e.get('result', e)).get('response') or ''), 'final')
    if typ in ('agent_message.delta', 'response.output_text.delta'):
        return Event('assistant_delta', str(e.get('delta') or ''), str(e.get('item_id', '')))
    if typ not in ('item.started', 'item.updated', 'item.completed', 'step_update'):
        return None
    item = obj(e.get('item') or e.get('step_update'))
    key = str(item.get('id', item.get('step_index', '')))
    kind = item.get('type') or item.get('step_type')
    if kind in ('agent_message', 'agent_response'):
        delta = item.get('text_delta') or item.get('delta')
        if delta:
            return Event('assistant_delta', str(delta), key)
        if item.get('text'):
            return Event('assistant_message', str(item['text']), key)
    if kind == 'reasoning' and isinstance(item.get('summary'), str):
        return Event('reasoning_summary', clean(item['summary']), key)
    if kind == 'file_change' and typ == 'item.completed':
        changes = item.get('changes')
        fcount = None
        if isinstance(changes, list):
            paths = {c.get('path') for c in changes if isinstance(c, dict) and isinstance(c.get('path'), str) and c['path']}
            if paths:
                fcount = len(paths)
        return Event('file_changed', 'зміни файлів', key,
                     tool_name='file_change', operation_type='file_change',
                     result='ok', status='completed', file_count=fcount)
    if kind not in ('tool', 'command_execution', 'mcp_tool_call'):
        return None
    info = obj(item.get('tool_info'))
    params = obj(info.get('parameters'))
    server = item.get('server') or params.get('ServerName')
    tool = item.get('tool') or params.get('ToolName') or item.get('tool_name') or kind
    raw_tool = str(tool)
    op_type = OP_TYPES.get(raw_tool, 'tool')
    label = f'{server}.{tool}' if server else raw_tool
    desc = {
        'termux_command': 'команда Termux',
        'gh': 'GitHub CLI',
        'project_info': 'середовище',
        'git_status': 'стан Git',
        'command_execution': 'системна команда',
    }.get(raw_tool, 'інструмент')
    label = clean(label)[:120] + ' · ' + desc
    status = str(item.get('status') or item.get('state') or '').lower()
    if typ == 'item.started' or status in ('active', 'in_progress', 'running'):
        return Event('tool_started', label, key,
                     tool_name=raw_tool, operation_type=op_type,
                     result='', status='running')
    result = obj(item.get('result'))
    content = result.get('content')
    data = obj(info.get('output'))
    if isinstance(content, list) and content:
        data = obj(obj(content[0]).get('text'))
    code = item.get('exit_code', data.get('exit_code'))
    timed_out = bool(data.get('timed_out') or status in ('timeout', 'timed_out'))
    cancelled = status in ('cancelled', 'canceled', 'aborted')
    uncertain = status in ('uncertain', 'unknown', 'unknown_outcome')
    failed = (
        timed_out
        or cancelled
        or uncertain
        or status in ('failed', 'error')
        or bool(item.get('error'))
        or bool(result.get('isError'))
    )
    res_state = (
        'timeout' if timed_out else
        'cancelled' if cancelled else
        'uncertain' if uncertain else
        ('failed' if failed or code else 'ok')
    )
    if timed_out:
        label += ' · тайм-аут'
    elif cancelled:
        label += ' · скасовано'
    elif uncertain:
        label += ' · невизначений результат'
    else:
        label += ' · ' + ('помилка виклику' if failed else 'виконано')
    if type(code) is int:
        label += f' · exit={code}'
        if code and not (timed_out or cancelled):
            label += ' · помилка команди'
    duration = item.get('duration_seconds')
    if isinstance(duration, (int, float)):
        label += f' · {duration:.2f} с'
    return Event(
        'tool_failed' if res_state != 'ok' else 'tool_completed',
        label,
        key,
        code=code if type(code) is int else None,
        job=str(data.get('id') or ''),
        tool_name=raw_tool,
        operation_type=op_type,
        result=res_state,
        status=status or res_state,
    )


def _split_safe_delta(buf: str) -> tuple[str, str]:
    """Split buffered delta into (safe_to_clean_and_emit, holdback_tail)."""
    if '\n' in buf:
        head, _, tail = buf.rpartition('\n')
        return head + '\n', tail
    idx = buf.rfind(' ')
    if idx <= 0:
        return '', buf
    cand = buf[:idx + 1]
    tail = buf[idx + 1:]
    if '\x1b' in cand and ANSI.sub('', cand) == cand:
        # Unfinished ANSI sequence before space; hold back from last ESC.
        esc = cand.rfind('\x1b')
        return cand[:esc], cand[esc:] + tail
    if _SECRET_WAIT_WS.search(cand):
        return '', buf
    return cand, tail


class Stream:
    def __init__(self, agent, resumed=False):
        self.agent, self.resumed = agent, resumed
        self.messages = {}
        self.seen = {}
        self.sequence = {}
        self.positions = {}
        self.started = {}
        self.emitted_len = {}
        self.active_key = ''
        self.pending = StringIO()
        self.last = StringIO()
        self.evidence = ''
        self.failures = 0

    @property
    def response(self):
        return self.last.getvalue()

    def feed(self, event):
        if not event:
            return ''
        kind, value, key = event.kind, event.text, event.key
        if event.event_id:
            if event.event_id in self.seen:
                return ''
            if len(self.seen) >= 8192:
                self.seen.pop(next(iter(self.seen)))
            self.seen[event.event_id] = True
        if kind.startswith('assistant_'):
            if event.sequence is not None:
                if self.sequence.get(key, -1) >= event.sequence:
                    return ''
                self.sequence[key] = event.sequence
            if len(self.messages) >= 64 and key not in self.messages:
                old = next(iter(self.messages))
                self.messages.pop(old)
                self.sequence.pop(old, None)
                self.positions.pop(old, None)
                self.emitted_len.pop(old, None)
            buffer = self.messages.get(key)
            if buffer is None:
                buffer = StringIO()
                self.messages[key] = buffer
            self.active_key = key
            if kind == 'assistant_delta':
                text = value
                if buffer.tell() + len(value) > 2**21:
                    raise ValueError('Повідомлення перевищує 2 Mi символів')
                buffer.write(value)
            else:
                previous = self.response if key == 'final' else buffer.getvalue()
                if not previous and not key and value.startswith(self.response):
                    previous = self.response
                if not value or value.strip() == previous.strip() or previous.startswith(value):
                    return self.flush() if value and self.pending.getvalue() else ''
                position = self.positions.get(key, len(previous))
                text = value[position:] if value.startswith(previous) else value
                buffer.seek(0)
                buffer.truncate()
                if len(value) > 2**21:
                    raise ValueError('Повідомлення перевищує 2 Mi символів')
                buffer.write(value)
            self.last = buffer
            self.positions[key] = buffer.tell()
            if kind == 'assistant_delta':
                combined = self.pending.getvalue() + text
                emit, hold = _split_safe_delta(combined)
                self.pending = StringIO()
                if hold:
                    self.pending.write(hold)
                return clean(emit) if emit else ''
            self.pending.write(text)
            return self.flush()
        if kind == 'tool_started':
            if key in self.started:
                return ''
            self.started[key] = time.monotonic()
            value += ' · початок'
        elif kind in ('tool_completed', 'tool_failed', 'file_changed'):
            if kind == 'tool_failed':
                self.failures += 1
            started = self.started.pop(key, None)
            if started and not value.endswith(' с'):
                value += f' · {time.monotonic() - started:.2f} с'
            self.evidence = (self.evidence + kind + ' ' + value + '\n')[-4000:]
        elif kind != 'reasoning_summary':
            return ''
        return self.flush() + f'[{self.agent}] {value}\n'

    def flush_partial(self, force=False):
        """Flush buffered partial delta text without appending artificial newlines
        or stripping trailing spaces; hold back incomplete secret/ANSI tails unless force=True."""
        val = self.pending.getvalue()
        if not val:
            return ''
        if force:
            self.pending = StringIO()
            return clean(val)
        m = _PARTIAL_TAIL_HOLD.search(val)
        if m:
            idx = m.start()
            safe = val[:idx]
            hold = val[idx:]
            self.pending = StringIO()
            self.pending.write(hold)
            return clean(safe) if safe else ''
        self.pending = StringIO()
        return clean(val)

    def flush(self):
        value, self.pending = self.pending.getvalue(), StringIO()
        return clean(value.rstrip()) + '\n' if value.strip() else ''
