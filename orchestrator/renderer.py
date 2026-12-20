"""Read-only terminal presentation of the persistent event cursor."""
from collections import Counter, OrderedDict
from dataclasses import dataclass
import json
import os
import re
import shutil
import sys
import time
import unicodedata

from .events import ANSI, clean, terminal, _PARTIAL_TAIL_HOLD, OP_TYPES

MODES = ('compact', 'minimal', 'verbose', 'plain')
THEMES = ('default', 'bright', 'mono')
STYLE = {'codex': 36, 'agy': 94, 'system': 90, 'warning': 33, 'error': 31, 'success': 32, 'user': 35}
NAMES = {'codex': 'Codex', 'agy': 'Antigravity'}
SHORT_NAMES = {'codex': 'Cdx', 'agy': 'Agy'}
TOOLS = {
    'read': 'читань',
    'search': 'пошуків',
    'list': 'списків',
    'git': 'Git',
    'command': 'команд',
    'verify': 'запитів перевірок',
    'github': 'GitHub',
    'info': 'діагностик',
    'file_change': 'змін файлів',
    'read_file': 'читань',
    'search_files': 'пошуків',
    'list_files': 'списків',
    'git_status': 'Git',
    'git_diff': 'Git',
    'git_log': 'Git',
    'command_execution': 'команд',
    'termux_command': 'команд',
    'command_start': 'команд',
    'verification_results': 'запитів перевірок',
}
OP_PRIORITY = {
    'command': 4,
    'verify': 4,
    'github': 3,
    'file_change': 3,
    'git': 2,
    'tool': 2,
    'search': 1,
    'list': 1,
    'read': 1,
    'info': 1,
}

_PROTO_STATUS = re.compile(r'^\s*ORCHESTRATOR_STATUS:\s*(DONE|CONTINUE)\s*$')
_PROTO_ACK = re.compile(r'^\s*HANDOFF_ACK:\s*([0-9a-fA-F]{16,64})\s*$')
_QUOTA_TOKEN = re.compile(r'(~?≈?(?:\d+(?:\.\d+)?%|<1%|>99%)(?:\s*!)?|N/A|\?)')
MAX_STREAM_KEYS = 32
MAX_STREAM_RUNS = 16
MAX_STREAM_CHARS = 262144


def _calc_phys_lines(widths: list[int], term_width: int) -> int:
    if not widths:
        return 0
    w = max(1, term_width)
    return sum(max(1, (rw + w - 1) // w) if rw > 0 else 1 for rw in widths)


def validate(cfg):
    ui, u = cfg['ui'], cfg['usage']
    bool_keys = ('color', 'animations', 'ascii', 'show_quota', 'show_context', 'show_tools')
    if (
        ui['mode'] not in MODES
        or ui['theme'] not in THEMES
        or not isinstance(ui['status_items'], list)
        or not all(isinstance(k, str) for k in ui['status_items'])
        or any(type(ui[k]) is not bool for k in bool_keys)
        or ('show_previews' in ui and type(ui['show_previews']) is not bool)
        or type(u['enabled']) is not bool
        or type(u['refresh_seconds']) is not int
        or not 120 <= u['refresh_seconds'] <= 300
        or not isinstance(u['warning_thresholds'], list)
        or not all(type(x) is int and 0 <= x <= 100 for x in u['warning_thresholds'])
    ):
        raise ValueError('Перевірте ui та usage у config.json')


def mode(ui):
    if (
        not sys.stdout.isatty()
        or os.environ.get('TERM') == 'dumb'
        or 'NO_COLOR' in os.environ
        or not ui['color']
        or ui['theme'] == 'mono'
    ):
        return 'plain'
    return ui['mode']


def style(value, key, ui):
    text = terminal(value)
    if mode(ui) == 'plain':
        return text
    code = STYLE.get(key, 90)
    if ui['theme'] == 'bright' and code < 90:
        code += 60
    return f'\033[{code}m{text}\033[0m'


def cells(text):
    return sum(
        0 if unicodedata.combining(c) or c in '\ufe0f\u200d' else
        2 if unicodedata.east_asian_width(c) in 'WF' or ord(c) >= 0x1f300 else 1
        for c in text
    )


def fit(text, width):
    result = []
    for char in ' '.join(terminal(text).split()):
        width -= cells(char)
        if width < 0:
            break
        result.append(char)
    return ''.join(result)


def _fmt_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec >= 60:
        return f'{sec // 60:02d}:{sec % 60:02d}'
    return f'{sec} с'


def _ops_plural_uk(n: int) -> str:
    mod10 = n % 10
    mod100 = n % 100
    if mod10 == 1 and mod100 != 11:
        return f'ще {n} операція'
    if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
        return f'ще {n} операції'
    return f'ще {n} операцій'


def _looks_like_marker_prefix(line: str) -> bool:
    s = line.lstrip()
    if not s:
        return False
    for target in ('ORCHESTRATOR_STATUS:', 'HANDOFF_ACK:'):
        if s.startswith(target) or target.startswith(s):
            return True
    return False


def _quota_token_style(token: str, ui: dict) -> str:
    if mode(ui) == 'plain':
        return token
    raw = token.lstrip('~≈').rstrip(' !')
    if raw in ('?', 'N/A'):
        return style(token, 'system', ui)
    if raw == '<1%':
        num = 0.5
    elif raw == '>99%':
        num = 99.5
    else:
        try:
            num = float(raw.rstrip('%'))
        except ValueError:
            return style(token, 'system', ui)
    if num <= 0 or num < 5:
        key = 'error'
    elif num <= 30 or token.endswith('!') or token.startswith('~'):
        key = 'warning'
    else:
        key = 'success'
    return style(token, key, ui)


def style_panel_row(row: str, agent_key: str, is_quota: bool, ui: dict) -> str:
    if mode(ui) == 'plain':
        return terminal(row)
    if is_quota:
        parts = []
        last = 0
        for m in _QUOTA_TOKEN.finditer(row):
            if m.start() > last:
                parts.append(style(row[last:m.start()], 'system', ui))
            parts.append(_quota_token_style(m.group(0), ui))
            last = m.end()
        if last < len(row):
            parts.append(style(row[last:], 'system', ui))
        return ''.join(parts)
    if agent_key in ('codex', 'agy'):
        name = NAMES[agent_key]
        short = SHORT_NAMES[agent_key]
        for token in (name, short):
            idx = row.find(token)
            if idx >= 0:
                before = style(row[:idx], 'system', ui) if idx else ''
                mid = style(token, agent_key, ui)
                after = style(row[idx + len(token):], 'system', ui) if idx + len(token) < len(row) else ''
                return before + mid + after
    return style(row, 'system', ui)


@dataclass
class ActiveTool:
    key: tuple
    tool_id: str
    tool_name: str
    label: str
    operation_type: str
    agent: str
    run: int | None
    started_at: float
    priority: int


@dataclass(frozen=True)
class UIEvent:
    kind: str
    text: str
    agent: str = ''
    run: int | None = None
    model: str = ''
    key: str = ''
    duration: float | None = None
    event_id: int | None = None
    task_id: int | None = None
    timestamp: float | None = None
    severity: str = 'info'
    status: str = ''
    tool_name: str = ''
    tool_id: str = ''
    operation_type: str = ''
    result: str = ''
    exit_code: int | None = None
    file_count: int | None = None

    @classmethod
    def decode(cls, row, run):
        kind = row['kind']
        data = json.loads(row['detail']) if kind.startswith('ui.') else {'text': row['detail']}
        t_id = str(data.get('tool_id') or '')
        m_id = str(data.get('message_id') or '')
        key = t_id or m_id
        code = data.get('exit_code', data.get('code'))
        fcount = data.get('file_count')
        return cls(
            kind.removeprefix('ui.'),
            terminal(data['text']),
            run['agent'] if run else '',
            row['run_id'],
            run['model'] if run else '',
            key,
            data.get('duration'),
            row['id'],
            row['task_id'],
            row['created'],
            data.get('severity', 'info'),
            str(data.get('status') or ''),
            str(data.get('tool_name') or ''),
            t_id,
            str(data.get('operation_type') or ''),
            str(data.get('result') or ''),
            code if type(code) is int else None,
            fcount if type(fcount) is int and fcount > 0 else None,
        )


class Renderer:
    def __init__(self, state, tid, watch=True, cfg=None):
        from .engine import load_config
        self.state, self.tid = state, tid
        self.cfg = cfg or load_config(state.root)
        self.ui = self.cfg['ui']
        self.mode = mode(self.ui)
        self.dynamic = watch and self.mode != 'plain'
        self.lines = 0
        self.previous_rows = []
        self.previous_widths = []
        self.previous_term_width = 0
        self.counts = Counter()
        self.heading = None
        self.active_tools: dict[tuple, ActiveTool] = {}
        self._anon_seq = 0
        self._system_activity = ''
        self._system_activity_at = 0.0
        self.open_line = ''
        self._active_stream_key: tuple | None = None
        self._holds_by_key: OrderedDict[tuple, dict] = OrderedDict()
        self._streamed_by_key: OrderedDict[tuple, str] = OrderedDict()
        self._streamed_by_run: OrderedDict[int | None, str] = OrderedDict()
        self._pending_notices: list[tuple[str, str, str]] = []
        self.last_run = None
        self.last_tick = 0.0
        self.branch = None
        self.run = None
        self.monitor = getattr(state, 'monitor', None)
        if self.dynamic and not self.monitor:
            from .usage import monitor
            self.monitor = monitor(state, self.cfg)

    @property
    def activity(self) -> str:
        return self.format_activity(width=80)

    @activity.setter
    def activity(self, value: str) -> None:
        self._system_activity = value or ''
        if not value:
            self.active_tools.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._flush_assistant_holds(final=True)
        self._close_open_line()
        self._emit_pending_notices()
        self.clear()
        self.summary()

    def _physical_panel_lines(self) -> int:
        if not self.lines:
            return 0
        if not self.previous_widths:
            return self.lines
        cur_w = max(1, shutil.get_terminal_size((80, 24)).columns)
        now_phys = _calc_phys_lines(self.previous_widths, cur_w)
        prev_phys = _calc_phys_lines(self.previous_widths, self.previous_term_width or cur_w)
        return max(self.lines, now_phys, prev_phys)

    def clear(self):
        if self.lines:
            phys = self._physical_panel_lines()
            sys.stdout.write('\r\033[2K' + ('\033[1A\r\033[2K' * (phys - 1)))
            self.lines = 0
            self.previous_rows = []
            self.previous_widths = []
            self.previous_term_width = 0
            sys.stdout.flush()

    def _close_open_line(self):
        if self.open_line:
            sys.stdout.write('\n')
            sys.stdout.flush()
            self.open_line = ''

    def line(self, label, value, key='system'):
        self._flush_assistant_holds(final=True)
        self._close_open_line()
        self.clear()
        prefix = style(label, key, self.ui)
        print(prefix + ' ' + terminal(value).rstrip('\n'), flush=True)
        self.heading = None

    def summary(self):
        if self.counts:
            self._flush_assistant_holds(final=True)
            self._close_open_line()
            self.line(
                'Tools' if self.ui['ascii'] else 'Дії',
                ' / '.join(f'{k} {n}' for k, n in self.counts.items()),
            )
            self.counts.clear()

    def _prune_other_runs(self, current_run: int | None):
        if current_run is None:
            return
        stale = [k for k, op in self.active_tools.items() if op.run is not None and op.run != current_run]
        for k in stale:
            self.active_tools.pop(k, None)

    def _infer_tool_identity(self, e: UIEvent) -> tuple[str, str, str]:
        tname = e.tool_name
        if not tname and e.text:
            first = e.text.split(' · ', 1)[0].strip()
            tname = first.split('.')[-1] if first else ''
        op_type = e.operation_type or OP_TYPES.get(tname, 'file_change' if e.kind == 'file_changed' else 'tool')
        label = e.text.split(' · ', 1)[0].strip() if e.text else (tname or op_type)
        return tname or label, op_type, label or tname or 'tool'

    def _register_tool_start(self, e: UIEvent):
        self._prune_other_runs(e.run)
        tname, op_type, label = self._infer_tool_identity(e)
        tid = e.tool_id or e.key
        now = time.monotonic()
        prio = OP_PRIORITY.get(op_type, 2)
        if tid:
            key = (e.run or 0, tid)
            if key in self.active_tools:
                return
            self.active_tools[key] = ActiveTool(key, tid, tname, label, op_type, e.agent, e.run, now, prio)
        else:
            self._anon_seq += 1
            key = (e.run or 0, f'_anon_{self._anon_seq}')
            self.active_tools[key] = ActiveTool(key, '', tname, label, op_type, e.agent, e.run, now, prio)

    def _complete_tool(self, e: UIEvent):
        tname, _, label = self._infer_tool_identity(e)
        tid = e.tool_id or e.key
        if tid:
            key = (e.run or 0, tid)
            if key in self.active_tools:
                self.active_tools.pop(key, None)
                return
        # Anonymous fallback: remove oldest matching tool of the same run and name.
        for k, op in list(self.active_tools.items()):
            if (op.run or 0) == (e.run or 0) and (not tname or op.tool_name == tname or op.label == label):
                self.active_tools.pop(k, None)
                return

    def format_activity(self, width: int = 80, now_mono: float | None = None) -> str:
        now_m = time.monotonic() if now_mono is None else now_mono
        if self.active_tools:
            ordered = sorted(self.active_tools.values(), key=lambda op: (-op.priority, op.started_at))
            if width >= 88 and len(ordered) > 1:
                shown = ordered[:3]
                parts = [f'{op.label} {_fmt_duration(now_m - op.started_at)}' for op in shown]
                extra = len(ordered) - len(shown)
                if extra > 0:
                    parts.append(f'more {extra}' if self.ui['ascii'] else _ops_plural_uk(extra))
                return (' | ' if self.ui['ascii'] else ' · ').join(parts)
            top = ordered[0]
            head = f'{top.label} {_fmt_duration(now_m - top.started_at)}'
            extra = len(ordered) - 1
            if extra > 0:
                sep = ' | ' if self.ui['ascii'] else ' · '
                tail = f'more {extra}' if self.ui['ascii'] else _ops_plural_uk(extra)
                return head + sep + tail
            return head
        if self._system_activity:
            elapsed = max(0, int(now_m - self._system_activity_at)) if self._system_activity_at else 0
            return f'{self._system_activity} {elapsed} с' if elapsed else self._system_activity
        return ''

    def _emit_pending_notices(self):
        if not self._pending_notices:
            return
        notices, self._pending_notices = list(self._pending_notices), []
        for label, text, key in notices:
            self.line(label, text, key)

    def _stream_state_for(self, key_pair: tuple, agent: str = '', model: str = '') -> dict:
        st = self._holds_by_key.get(key_pair)
        if st is None:
            st = {'delta': '', 'marker': '', 'fence': False, 'agent': agent, 'model': model}
            self._holds_by_key[key_pair] = st
            while len(self._holds_by_key) > MAX_STREAM_KEYS:
                _, evicted = self._holds_by_key.popitem(last=False)
                # Ensure evicted stream drops no unprinted partial hold.
                evicted.clear()
        else:
            if agent:
                st['agent'] = agent
            if model:
                st['model'] = model
            self._holds_by_key.move_to_end(key_pair)
        return st

    def _record_streamed(self, key_pair: tuple, run_id: int | None, piece: str, replace: bool = False):
        if replace:
            cur_k = piece
            cur_r = piece
        else:
            cur_k = self._streamed_by_key.get(key_pair, '') + piece
            cur_r = self._streamed_by_run.get(run_id, '') + piece
        if len(cur_k) > MAX_STREAM_CHARS:
            cur_k = cur_k[-MAX_STREAM_CHARS:]
        if len(cur_r) > MAX_STREAM_CHARS:
            cur_r = cur_r[-MAX_STREAM_CHARS:]
        self._streamed_by_key[key_pair] = cur_k
        self._streamed_by_key.move_to_end(key_pair)
        while len(self._streamed_by_key) > MAX_STREAM_KEYS:
            self._streamed_by_key.popitem(last=False)
        self._streamed_by_run[run_id] = cur_r
        self._streamed_by_run.move_to_end(run_id)
        while len(self._streamed_by_run) > MAX_STREAM_RUNS:
            self._streamed_by_run.popitem(last=False)

    def _filter_protocol_line(self, line_with_nl: str, st: dict) -> str:
        """In compact/minimal modes, translate standalone protocol lines outside code fences."""
        stripped_nl = line_with_nl.rstrip('\r\n')
        has_nl = line_with_nl.endswith('\n')
        lead = stripped_nl.lstrip()
        if lead.startswith(('```', '~~~')):
            st['fence'] = not st['fence']
            return line_with_nl
        if self.mode in ('compact', 'minimal') and not st['fence']:
            m_ack = _PROTO_ACK.match(stripped_nl)
            if m_ack:
                label = 'State' if self.ui['ascii'] else 'Стан'
                self._pending_notices.append((label, 'Передавання контексту підтверджено.', 'system'))
                return ''
            m_st = _PROTO_STATUS.match(stripped_nl)
            if m_st:
                done = (m_st.group(1) == 'DONE')
                if done:
                    self._pending_notices.append(('OK', 'Завдання завершено.', 'success'))
                else:
                    label = 'State' if self.ui['ascii'] else 'Стан'
                    self._pending_notices.append((label, 'Потрібне продовження.', 'warning'))
                return ''
        return stripped_nl + ('\n' if has_nl else '')

    def _write_assistant_chunk(self, text: str, e: UIEvent, final: bool = False):
        key_pair = (e.run, e.key or '')
        st = self._stream_state_for(key_pair, e.agent, e.model)
        if not text and not final:
            return
        if self._active_stream_key is not None and self._active_stream_key != key_pair:
            self._close_open_line()
        self._active_stream_key = key_pair
        if self.heading is not None and self.heading != (e.run, e.agent):
            self._close_open_line()
            self.heading = None
        if not self.open_line and not st['marker'] and not st['delta'] and self.counts:
            self.summary()
        self.clear()
        combined = st['delta'] + text
        st['delta'] = ''
        if not final and combined:
            # Hold back only incomplete secret or split ANSI escape tail for THIS (run, message_id).
            if '\x1b' in combined and ANSI.sub('', combined) == combined:
                esc = combined.rfind('\x1b')
                st['delta'] = combined[esc:]
                combined = combined[:esc]
            else:
                m = _PARTIAL_TAIL_HOLD.search(combined)
                if m and '\n' not in combined[m.start():]:
                    st['delta'] = combined[m.start():]
                    combined = combined[:m.start()]
        cleaned = terminal(clean(combined)) if combined else ''
        if not cleaned and not (final and st['marker']):
            return

        # Stream line-by-line while keeping sub-line chunks immediate unless potential protocol marker.
        buf = st['marker'] + cleaned
        st['marker'] = ''
        open_cur = self.open_line
        out_parts = []
        pos = 0
        while pos < len(buf):
            nl = buf.find('\n', pos)
            if nl < 0:
                rem = buf[pos:]
                if (
                    not final
                    and self.mode in ('compact', 'minimal')
                    and not open_cur
                    and not st['fence']
                    and _looks_like_marker_prefix(rem)
                ):
                    st['marker'] = rem
                else:
                    if final:
                        filtered = self._filter_protocol_line(rem, st)
                        if filtered:
                            out_parts.append(filtered)
                            open_cur += filtered
                    else:
                        out_parts.append(rem)
                        open_cur += rem
                break
            seg = buf[pos:nl + 1]
            pos = nl + 1
            if open_cur:
                full_line = open_cur + seg
                if full_line.lstrip().startswith(('```', '~~~')):
                    st['fence'] = not st['fence']
                out_parts.append(seg)
                open_cur = ''
            else:
                filtered = self._filter_protocol_line(seg, st)
                if filtered:
                    out_parts.append(filtered)
                    if not filtered.endswith('\n'):
                        open_cur += filtered

        to_print = ''.join(out_parts)
        self.open_line = open_cur
        if to_print:
            if self.heading != (e.run, e.agent):
                prefix = style(NAMES.get(e.agent, 'AI'), e.agent or 'system', self.ui)
                head_val = terminal(e.model).rstrip('\n')
                print((prefix + ' ' + head_val).rstrip() if not head_val else prefix + ' ' + head_val, flush=True)
                self.heading = (e.run, e.agent)
            sys.stdout.write(to_print)
            sys.stdout.flush()

    def _flush_assistant_holds(self, final: bool = False):
        for key_pair, st in list(self._holds_by_key.items()):
            if st.get('delta') or st.get('marker'):
                run_id, msg_key = key_pair
                agent = st.get('agent') or (self.heading[1] if self.heading else '')
                model = st.get('model') or ''
                dummy = UIEvent('assistant_delta', '', agent, run_id, model, key=msg_key)
                self._write_assistant_chunk('', dummy, final=final)
            if final:
                st['fence'] = False

    def event(self, row):
        if row['run_id'] and row['run_id'] != self.last_run:
            self.run = self.state.one('SELECT agent,model FROM runs WHERE id=?', (row['run_id'],))
            self.last_run = row['run_id']
        self.render(UIEvent.decode(row, self.run if row['run_id'] else None))

    def render(self, e: UIEvent):
        k = e.kind
        if k == 'transition' and (' → uncertain ' in e.text or ' → interrupted ' in e.text):
            self.active_tools.clear()
            self.summary()
            self.line('Невідомий наслідок', e.text, 'warning')
            return
        if k == 'output':
            self._flush_assistant_holds(final=True)
            self._close_open_line()
            self.clear()
            print(e.text, flush=True)
            return
        if k == 'job_progress':
            if self.mode == 'compact' and e.status in ('passed', 'cached') and e.severity != 'error':
                self.counts['перевірок пройдено'] += 1
            elif self.mode != 'minimal' or e.status not in ('passed', 'cached'):
                self.summary()
                self.line('Перевірка', e.text, 'error' if e.status == 'failed' else 'system')
            return
        if k in ('activity', 'context_updated', 'quota_updated'):
            if k == 'activity':
                self._system_activity = e.text
                self._system_activity_at = time.monotonic()
            return
        if k == 'run_started':
            self._flush_assistant_holds(final=True)
            self._close_open_line()
            self._emit_pending_notices()
            self.active_tools.clear()
            self._system_activity = ''
            self._active_stream_key = None
            self._holds_by_key.clear()
            self.summary()
            self.heading = None
            self.last_tick = 0.0
            if self.mode not in ('verbose', 'plain'):
                return
        if k in ('tool_started', 'tool_completed', 'file_changed', 'tool_failed'):
            if k == 'tool_started':
                self._register_tool_start(e)
            else:
                self._complete_tool(e)
            failed_like = (
                k == 'tool_failed'
                or e.result in ('failed', 'timeout', 'cancelled', 'uncertain')
                or e.status in ('failed', 'timeout', 'cancelled', 'uncertain')
                or (type(e.exit_code) is int and e.exit_code != 0)
            )
            if not failed_like:
                if not self.ui['show_tools'] or self.mode == 'minimal':
                    return
                if self.mode == 'compact':
                    if k != 'tool_started':
                        tname, op_type, _ = self._infer_tool_identity(e)
                        if k == 'file_changed':
                            self.counts['змін файлів'] += (e.file_count or 1)
                        else:
                            bucket = TOOLS.get(tname) or TOOLS.get(op_type, 'викликів')
                            self.counts[bucket] += 1
                    return
            self.summary()
            duration = '' if e.duration is None else f' ({e.duration:.2f} с)'
            outcome_tag = ''
            if e.result == 'timeout' and 'тайм-аут' not in e.text.lower():
                outcome_tag = ' [тайм-аут]'
            elif e.result == 'cancelled' and 'скасовано' not in e.text.lower():
                outcome_tag = ' [скасовано]'
            elif e.result == 'uncertain' and 'невизначений' not in e.text.lower():
                outcome_tag = ' [невизначений результат]'
            color_key = 'error' if failed_like else 'system'
            if e.result in ('cancelled', 'uncertain') and k == 'tool_failed':
                color_key = 'warning' if e.result == 'uncertain' else 'error'
            self.line(NAMES.get(e.agent, 'MCP') + ' ' + k, e.text + outcome_tag + duration, color_key)
            return
        if k == 'assistant_delta':
            key_pair = (e.run, e.key or '')
            self._record_streamed(key_pair, e.run, e.text, replace=False)
            self._write_assistant_chunk(e.text, e, final=False)
            return
        if k == 'assistant_message':
            key_pair = (e.run, e.key or '')
            already = self._streamed_by_key.get(key_pair, '')
            if not already and e.key in ('', 'final'):
                already = self._streamed_by_run.get(e.run, '')
            val = e.text
            if already:
                norm_already = terminal(clean(already))
                if (
                    not val
                    or val.strip() == norm_already.strip()
                    or norm_already.startswith(val)
                    or (len(already) >= MAX_STREAM_CHARS and val.endswith(norm_already[-4096:]))
                ):
                    self._flush_assistant_holds(final=True)
                    self._close_open_line()
                    self._emit_pending_notices()
                    return
                if val.startswith(norm_already):
                    suffix = val[len(norm_already):]
                    self._record_streamed(key_pair, e.run, suffix, replace=False)
                    self._write_assistant_chunk(suffix, e, final=True)
                    self._close_open_line()
                    self._emit_pending_notices()
                    return
                self._flush_assistant_holds(final=True)
                self._close_open_line()
            self._record_streamed(key_pair, e.run, val, replace=True)
            self._write_assistant_chunk(val, e, final=True)
            self._close_open_line()
            self._emit_pending_notices()
            return
        if k in ('system_error', 'task_failed', 'system_warning', 'agent_switched', 'task_completed'):
            self._flush_assistant_holds(final=True)
            self._close_open_line()
            self._emit_pending_notices()
            self.summary()
            if k != 'system_warning':
                self.active_tools.clear()
                self._system_activity = ''
            if self.dynamic and k in ('agent_switched', 'task_completed', 'task_failed'):
                self.monitor.refresh(force=True)
            key = {'task_completed': 'success', 'agent_switched': 'warning', 'system_warning': 'warning'}.get(k, 'error')
            self.line({'task_completed': 'OK', 'agent_switched': 'Перехід', 'system_warning': 'Увага'}.get(k, 'Помилка'), e.text, key)
        elif k in ('system_info', 'run_started', 'reasoning_summary', 'checkpoint_saved', 'retry_scheduled'):
            if self.mode == 'minimal' or (self.mode == 'compact' and k in ('checkpoint_saved', 'reasoning_summary')):
                return
            self._flush_assistant_holds(final=True)
            self._close_open_line()
            self._emit_pending_notices()
            self.summary()
            self.line('ai-agent' if self.mode != 'compact' else 'Стан', e.text)

    def _panel_with_meta(self):
        from .gitstate import git
        t = self.state.one(
            '''SELECT t.created,t.updated,t.result,t.status,t.options,p.path
               FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.id=?''',
            (self.tid,),
        )
        if self.branch is None:
            self.branch = git(t['path'], 'symbolic-ref', '--short', 'HEAD', allow_failure=True) or 'HEAD'
        run = self.state.one(
            """SELECT r.id,r.agent,r.status,r.model,r.started,r.finished,r.full_access,p.mcp_ready,n.session_id
               FROM runs r LEFT JOIN execution_provenance p ON p.run=r.id
               LEFT JOIN native_sessions n ON n.id=r.native_id
               WHERE r.task_id=? ORDER BY r.id DESC LIMIT 1""",
            (self.tid,),
        )
        job = self.state.one("SELECT count(*) FROM jobs WHERE task_id=? AND state='running'", (self.tid,))[0]
        now = time.time()
        cd_rows = self.state.all('SELECT agent,blocked_until FROM quota_state WHERE blocked_until>? ORDER BY blocked_until LIMIT 2', (now,))
        active = bool(run and run['status'] == 'running')
        if run and not active:
            self._prune_other_runs(-1)
        elapsed = max(0, int((t['updated'] if t['result'] is not None else now) - t['created']))
        attempt = max(0, int((run['finished'] or now) - run['started'])) if run else 0
        raw_agent = run['agent'] if run else ''
        width, height = shutil.get_terminal_size((80, 24))
        short_mode = width < 56
        agent_name = (SHORT_NAMES if short_mode else NAMES).get(raw_agent, '?') if run else '?'
        # Never substitute config assumptions when runs.model is empty/unknown.
        actual_model = (run['model'] if run and run['model'] else '')
        act_text = self.format_activity(width=width)
        if not act_text:
            act_text = f'jobs {job}' if job else t['status']
        elif job:
            act_text += (' | ' if self.ui['ascii'] else ' · ') + f'jobs {job}'
        settings = json.loads(t['options'] or '{}')
        prio_agent = (settings.get('order') or self.cfg['order'])[0]
        cd_text = ''
        if cd_rows:
            cd_parts = []
            for ag, until in cd_rows:
                rem_s = max(1, int(until - now))
                rem_lbl = f'{rem_s // 60}хв' if rem_s >= 60 else f'{rem_s}с'
                ag_lbl = ag.replace('agy:Gemini Models', 'Gem').replace('agy:Claude and GPT models', 'Cl/GPT') if width < 72 else ag
                cd_parts.append(f'{ag_lbl} {rem_lbl}')
            cd_text = ('CD ' if width < 64 else 'cooldown ') + ','.join(cd_parts)
        access_lbl = ('FULL' if width < 56 else 'FULL ACCESS') if (run['full_access'] if run else settings.get('full', False)) else 'SAFE'
        mcp_lbl = 'MCP ' + ('✓' if active and run['mcp_ready'] else '—')
        values = dict(
            project=os.path.basename(t['path']) + '/' + self.branch,
            task=f'#{self.tid}',
            agent=('' if active else ('ост.' if short_mode else 'останній ')) + agent_name,
            model=actual_model or ('?' if short_mode else 'авто/?'),
            priority='↑' + (SHORT_NAMES.get(prio_agent, prio_agent) if short_mode else prio_agent),
            mcp=mcp_lbl,
            access=access_lbl,
            time=f'{elapsed}с' if short_mode else f'{elapsed}/{attempt} с',
        )
        items = self.ui['status_items']
        ordered = ['agent', 'task', 'model', 'time', 'access', 'mcp', 'project', 'priority']
        parts = [values[x] for x in ordered if x in items]
        if cd_text:
            parts.append(cd_text)
        spinner = '|/-\\'[int(time.monotonic() * 3) % 4] if self.ui['animations'] else '>'
        sep = ' | ' if self.ui['ascii'] else ' · '

        row_entries = []  # list of (text, is_quota)
        if self.mode == 'minimal':
            min_parts = [values['agent'], values['task'], act_text]
            if cd_text:
                min_parts.append(cd_text)
            row_entries.append((sep.join(min_parts), False))
        elif width < 48:
            # Compact 32-47 column profile without losing critical fields.
            row_entries.append((f'{spinner} {values["task"]} {values["agent"]} {act_text}', False))
            r2 = [values['access'], values['mcp'], values['time']]
            if actual_model:
                r2.insert(0, actual_model)
            if cd_text:
                r2.append(cd_text)
            row_entries.append((sep.join(r2), False))
        elif width < 96:
            row_entries.append((spinner + ' ' + act_text, False))
            mid = max(2, min(4, len(parts) // 2 + 1))
            row_entries.append((sep.join(parts[:mid]), False))
            if parts[mid:]:
                row_entries.append((sep.join(parts[mid:]), False))
        else:
            row_entries.append((sep.join(parts), False))
            row_entries.append((spinner + ' ' + act_text, False))

        if self.ui['show_quota'] and self.monitor:
            for qline in self.monitor.compact(width):
                row_entries.append((qline, True))
        if self.ui['show_context'] and self.monitor:
            extra = self.state.one('SELECT estimate,budget FROM context_usage WHERE task=?', (self.tid,))
            ctx_lbl = 'Кнт ' if width < 52 else 'Контекст '
            add_lbl = ' / +' if width < 52 else ' / дод. '
            row_entries.append((
                ctx_lbl + self.monitor.context(run, t['path']) + add_lbl + (f'≈{extra[0]}/{extra[1]}' if extra else '?'),
                False,
            ))

        max_rows = max(1, height // 3)
        trimmed = []
        for text_row, is_q in row_entries[:max_rows]:
            if self.ui['ascii']:
                text_row = text_row.translate(str.maketrans({'≈': '~', '↑': '^', '✓': '+', '—': '-', '·': '|', '↻': '@'}))
            trimmed.append((fit(text_row, max(1, width - 2)), is_q))
        return trimmed, (raw_agent if active else '')

    def panel(self):
        trimmed, _ = self._panel_with_meta()
        return [r for r, _ in trimmed]

    def tick(self):
        if not self.dynamic or self.open_line or time.monotonic() - self.last_tick < .32:
            return
        self.last_tick = time.monotonic()
        if self.monitor:
            self.monitor.refresh()
            for warning in self.monitor.alerts():
                self.line('Увага', warning, 'warning')
        cur_w = max(1, shutil.get_terminal_size((80, 24)).columns)
        trimmed, active_agent = self._panel_with_meta()
        rows = [r for r, _ in trimmed]
        new_widths = [cells(r) for r in rows]
        if self.lines and rows == self.previous_rows:
            old_phys_then = _calc_phys_lines(self.previous_widths, self.previous_term_width or cur_w)
            old_phys_now = _calc_phys_lines(self.previous_widths, cur_w)
            new_phys_now = _calc_phys_lines(new_widths, cur_w)
            if old_phys_then == old_phys_now == new_phys_now:
                self.previous_term_width = cur_w
                return
        self.clear()
        self.previous_rows = rows
        self.previous_widths = new_widths
        self.previous_term_width = cur_w
        rendered = '\n'.join(style_panel_row(r, active_agent, is_q, self.ui) for r, is_q in trimmed)
        sys.stdout.write(rendered)
        self.lines = len(rows)
        sys.stdout.flush()


def preference(root, cfg, key, value):
    """Change only presentation settings, preserving private CLI overrides."""
    import fcntl
    from .mcp import atomic_json
    if key == 'show_previews':
        if type(value) is not bool:
            raise ValueError('on / off')
    else:
        allowed = MODES if key == 'mode' else THEMES
        if value not in allowed:
            raise ValueError(' / '.join(allowed))
    with (root / 'ui.lock').open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        path = root / 'config.json'
        if path.is_symlink():
            raise ValueError('config.json symlink')
        raw = json.loads(path.read_text()) if path.exists() else {}
        raw.setdefault('ui', {})[key] = value
        atomic_json(path, raw)
    cfg['ui'][key] = value


def prompt(ui):
    text = 'ai-agent > ' if ui['ascii'] else 'ai-agent › '
    if mode(ui) == 'plain':
        return text
    # GNU readline ignores the enclosed nonprinting control sequences.
    return '\001\033[35m\002' + text + '\001\033[0m\002'


def idle(ui, meter, context_info):
    """Refresh while waiting for the first key. Never redraw during line editing,
    never consume the first typed byte, and always restore ECHO/ICANON."""
    if mode(ui) not in ('compact', 'minimal') or not sys.stdin.isatty():
        return
    import select
    import termios
    try:
        fd = sys.stdin.fileno()
        original = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        return
    waiting = list(original)
    waiting[3] = original[3] & ~(termios.ICANON | termios.ECHO)
    cc = list(original[6])
    cc[termios.VMIN] = 1
    cc[termios.VTIME] = 0
    waiting[6] = cc
    previous = []
    prev_widths = []
    prev_term_w = 0

    def erase():
        nonlocal previous, prev_widths, prev_term_w
        if previous:
            cur_w = max(1, shutil.get_terminal_size((80, 24)).columns)
            phys_now = _calc_phys_lines(prev_widths, cur_w) if prev_widths else len(previous)
            phys_then = _calc_phys_lines(prev_widths, prev_term_w or cur_w) if prev_widths else len(previous)
            phys = max(len(previous), phys_now, phys_then)
            sys.stdout.write('\r\033[2K' + '\033[1A\r\033[2K' * (phys - 1))
            sys.stdout.flush()
            previous = []
            prev_widths = []
            prev_term_w = 0

    try:
        termios.tcsetattr(fd, termios.TCSANOW, waiting)
        while True:
            if select.select([fd], [], [], 0)[0]:
                break
            meter.refresh()
            width, height = shutil.get_terminal_size((80, 24))
            cur_w = max(1, width)
            q_lines = meter.compact(width) if ui['show_quota'] else []
            lines = [(q, True) for q in q_lines]
            if ui['show_context']:
                lines.append((context_info(), False))
            lines = [(fit(s, max(1, width - 2)), is_q) for s, is_q in lines[:max(1, height // 3)]]
            p_txt = 'ai-agent > ' if ui['ascii'] else 'ai-agent › '
            plain_lines = [s for s, _ in lines] + [p_txt]
            new_widths = [cells(s) for s in plain_lines]
            warnings = list(meter.alerts())
            wrap_changed = bool(
                previous
                and _calc_phys_lines(prev_widths, prev_term_w or cur_w) != _calc_phys_lines(prev_widths, cur_w)
            )
            if warnings or plain_lines != previous or wrap_changed:
                erase()
                for warning in warnings:
                    print(style(warning, 'warning', ui))
                for s, is_q in lines:
                    print(style_panel_row(s, '', is_q, ui))
                sys.stdout.write(style(p_txt, 'user', ui))
                sys.stdout.flush()
                previous = plain_lines
                prev_widths = new_widths
                prev_term_w = cur_w
            busy = any(t.is_alive() for t in meter.threads.values())
            if select.select([fd], [], [], .5 if busy else 2)[0]:
                break
    finally:
        try:
            erase()
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, original)
            except (OSError, termios.error):
                pass
