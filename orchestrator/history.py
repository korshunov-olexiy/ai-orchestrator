"""Read-only native history discovery and verified SQLite session catalog.
Never synthesize, repair, or edit provider session files."""
import collections
import dataclasses
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse, unquote
from .adapters import SESSION

MAX_LINE = 4 * 1024 * 1024
MAX_MESSAGES = 100
MAX_TEXT = 8000
PREVIEW_LIMIT = 140
CHUNK_BYTES = 262144
DIGEST_WINDOW = 4096
PARSER_VERSION = 3

VALIDATION_STATUSES = (
    'verified',
    'foreign_workspace',
    'mixed_workspace',
    'incomplete',
    'corrupted',
    'unknown',
    'internal_subagent',
    'unavailable',
    'revalidation_required',
)

SYNTHETIC_PREFIXES = (
    'Для кожного виклику ai-termux вкажи run_id=',
    'Лише читання. Використовуй MCP ai-termux ',
    'SAFE: лише читання. MCP ai-termux:',
    'MCP ai-termux доступний:',
)


@dataclasses.dataclass
class ScanStats:
    bytes_read: int = 0
    files_opened: int = 0
    git_subprocesses: int = 0
    sqlite_writes: int = 0
    cache_hits: int = 0
    incremental_hits: int = 0
    full_scans: int = 0
    prefix_sha_checks: int = 0
    workspace_rechecks: int = 0


LAST_SCAN_STATS = ScanStats()


@dataclasses.dataclass
class NativeSession:
    agent: str
    sid: str
    path: Path
    workspace: str
    modified: float
    messages: list
    warnings: int = 0
    preview: str = ''
    conversation_id: int | None = None
    last_preview: str = ''
    validation_status: str = 'verified'
    validation_reason: str = ''
    task_id: int | None = None
    task_status: str = ''
    known_workspaces: tuple = ()
    verified_stat: tuple = ()


@dataclasses.dataclass
class ValidationResult:
    provider: str
    sid: str
    path: Path
    source_identity: str
    device: int
    inode: int
    file_size: int
    mtime_ns: int
    ctime_ns: int
    structural_status: str
    validation_status: str
    validation_reason: str
    known_workspaces: list
    verified_offset: int
    head_sha256: str
    boundary_sha256: str
    first_preview: str
    last_preview: str
    last_activity: float
    warnings: int
    messages: list
    prefix_sha256: str = ''
    actual_stat: tuple = ()


def raw_path(value):
    if not isinstance(value, str) or not value or '\0' in value:
        return ''
    if value.startswith('file:'):
        u = urlparse(value)
        if u.netloc not in ('', 'localhost'):
            return ''
        value = unquote(u.path)
    return value if os.path.isabs(value) else ''


def path_norm(value):
    raw = raw_path(value)
    if not raw:
        return ''
    try:
        return os.path.realpath(raw)
    except (OSError, RuntimeError, ValueError):
        return ''


class WorkspaceResolver:
    """Bounded per-scan workspace ownership resolver using kernel (st_dev, st_ino)
    and Git worktree boundaries without unconditional casefolding."""

    def __init__(self, project, stats: ScanStats | None = None):
        self.stats = stats or ScanStats()
        self.cache: collections.OrderedDict[str, bool] = collections.OrderedDict()
        self.inode_cache: collections.OrderedDict[tuple[int, int], bool] = collections.OrderedDict()
        self.valid = False
        self.root_real = ''
        self.root_key = (0, 0)
        self.has_dot_git = False
        self.project_identity = ''
        raw = raw_path(str(project)) if project is not None else ''
        if not raw:
            return
        try:
            st = os.stat(raw)
            if not stat.S_ISDIR(st.st_mode):
                return
            real = os.path.realpath(raw)
            dot_git = Path(real) / '.git'
            if dot_git.exists() or dot_git.is_symlink():
                self.root_real = real
                self.root_key = (st.st_dev, st.st_ino)
                self.has_dot_git = True
            else:
                from .gitstate import repo_root
                self.stats.git_subprocesses += 1
                root = repo_root(real)
                rst = os.stat(root)
                self.root_real = os.path.realpath(root)
                self.root_key = (rst.st_dev, rst.st_ino)
                rg = Path(self.root_real) / '.git'
                self.has_dot_git = rg.exists() or rg.is_symlink()
            self.project_identity = f'{self.root_key[0]}:{self.root_key[1]}:{self.root_real}'
            self.valid = True
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.valid = False

    def _remember_str(self, key: str, val: bool) -> bool:
        self.cache[key] = val
        if len(self.cache) > 2048:
            self.cache.popitem(last=False)
        return val

    def _remember_ino(self, key: tuple[int, int], val: bool) -> bool:
        self.inode_cache[key] = val
        if len(self.inode_cache) > 1024:
            self.inode_cache.popitem(last=False)
        return val

    def belongs(self, workspace) -> bool:
        if not self.valid or not isinstance(workspace, str) or not workspace:
            return False
        cached = self.cache.get(workspace)
        if cached is not None:
            return cached
        raw = raw_path(workspace)
        if not raw:
            return self._remember_str(workspace, False)
        try:
            st = os.stat(raw)
        except OSError:
            return self._remember_str(workspace, False)
        if not stat.S_ISDIR(st.st_mode):
            return self._remember_str(workspace, False)
        w_key = (st.st_dev, st.st_ino)
        if w_key == self.root_key:
            return self._remember_str(workspace, True)
        ino_cached = self.inode_cache.get(w_key)
        if ino_cached is not None:
            return self._remember_str(workspace, ino_cached)
        if st.st_dev != self.root_key[0]:
            self._remember_ino(w_key, False)
            return self._remember_str(workspace, False)
        real_w = Path(os.path.realpath(raw))
        cur = real_w
        hit_dot_git = False
        reached_root = False
        while True:
            try:
                cst = os.stat(cur)
            except OSError:
                break
            if (cst.st_dev, cst.st_ino) == self.root_key:
                reached_root = True
                break
            if cst.st_dev != self.root_key[0]:
                break
            dg = cur / '.git'
            if dg.exists() or dg.is_symlink():
                hit_dot_git = True
                break
            if cur.parent == cur:
                break
            cur = cur.parent
        if not reached_root or hit_dot_git:
            if hit_dot_git:
                try:
                    from .gitstate import repo_root
                    self.stats.git_subprocesses += 1
                    r = repo_root(str(real_w))
                    rst = os.stat(r)
                    ok = (rst.st_dev, rst.st_ino) == self.root_key
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    ok = False
                self._remember_ino(w_key, ok)
                return self._remember_str(workspace, ok)
            self._remember_ino(w_key, False)
            return self._remember_str(workspace, False)
        if self.has_dot_git:
            self._remember_ino(w_key, True)
            return self._remember_str(workspace, True)
        try:
            from .gitstate import repo_root
            self.stats.git_subprocesses += 1
            r = repo_root(str(real_w))
            rst = os.stat(r)
            ok = (rst.st_dev, rst.st_ino) == self.root_key
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            ok = False
        self._remember_ino(w_key, ok)
        return self._remember_str(workspace, ok)


def belongs(workspace, project, *, resolver: WorkspaceResolver | None = None):
    if resolver is not None:
        return resolver.belongs(workspace)
    return WorkspaceResolver(project).belongs(workspace)


def unwrap_user_text(text):
    if not isinstance(text, str):
        return ''
    if '=== ПОЧАТКОВЕ ЗАВДАННЯ КОРИСТУВАЧА ===' in text:
        text = text.split('=== ПОЧАТКОВЕ ЗАВДАННЯ КОРИСТУВАЧА ===', 1)[1].split('\n=== ', 1)[0]
    else:
        lines = text.splitlines()
        while lines and (not lines[0].strip() or lines[0].startswith(SYNTHETIC_PREFIXES)):
            lines.pop(0)
        text = '\n'.join(lines)
        if text.startswith('Виконуй лише доручення користувача.'):
            return ''
    return text.strip()


def make_preview(text, limit=PREVIEW_LIMIT):
    from .events import clean, terminal
    body = unwrap_user_text(text)
    if not body:
        return ''
    body = ' '.join(terminal(clean(body)).split())
    return body[:limit - 1].rstrip() + '…' if len(body) > limit else body


def plain_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(v for v in (plain_text(x) for x in content) if v)
    if isinstance(content, dict):
        if str(content.get('type', content.get('kind', ''))).lower() in ('text', 'input_text', 'output_text') and isinstance(content.get('text'), str):
            return content['text']
        return plain_text(content.get('content', ''))
    return ''


def records(path):
    """Stream JSONL records without loading an entire rollout into RAM."""
    proc = None
    if str(path).endswith('.zst'):
        if not shutil.which('zstd'):
            return
        proc = subprocess.Popen(['zstd', '-dc', '--', str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        f = proc.stdout
    else:
        f = Path(path).open('rb')
    try:
        while True:
            line = f.readline(MAX_LINE + 1)
            if not line:
                break
            if len(line) > MAX_LINE:
                while line and not line.endswith(b'\n'):
                    line = f.readline(MAX_LINE + 1)
                yield None
                continue
            if not line.endswith(b'\n'):
                yield None
                break
            try:
                obj = json.loads(line.decode('utf-8-sig'))
            except (ValueError, UnicodeError):
                yield None
                continue
            yield obj if isinstance(obj, dict) else None
    finally:
        f.close()
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
            proc.wait()


def codex_meta(path):
    iterator = records(path)
    try:
        for i, r in enumerate(iterator):
            if i >= 20:
                break
            if r and r.get('type') == 'session_meta' and isinstance(r.get('payload'), dict):
                return r['payload']
        return {}
    finally:
        iterator.close()


def add_message(messages, role, text):
    if not isinstance(text, str) or not text.strip():
        return
    if role == 'user':
        text = unwrap_user_text(text)
        if not text:
            return
    from .events import clean
    text = clean(text.strip())[:MAX_TEXT]
    if messages and messages[-1] == (role, text):
        return
    messages.append((role, text))


def codex_record_workspaces(r):
    p = r.get('payload')
    if not isinstance(p, dict):
        return
    if r.get('type') in ('session_meta', 'turn_context'):
        if isinstance(p.get('cwd'), str) and p['cwd']:
            yield p['cwd']
        roots = p.get('runtime_workspace_roots')
        if isinstance(roots, list):
            for x in roots:
                if isinstance(x, str) and x:
                    yield x
    elif r.get('type') == 'event_msg' and p.get('type') == 'thread_settings_applied':
        ts = p.get('thread_settings')
        if isinstance(ts, dict):
            if isinstance(ts.get('cwd'), str) and ts['cwd']:
                yield ts['cwd']
            roots = ts.get('runtime_workspace_roots')
            if isinstance(roots, list):
                for x in roots:
                    if isinstance(x, str) and x:
                        yield x


def codex_user_event(r):
    if r.get('type') != 'event_msg':
        return ''
    p = r.get('payload')
    if not isinstance(p, dict):
        return ''
    if p.get('type') == 'user_message' and isinstance(p.get('message'), str):
        return p['message']
    if p.get('type') == 'item_completed' and isinstance(p.get('item'), dict) and p['item'].get('type') == 'UserMessage':
        return plain_text(p['item'].get('content'))
    return ''


def codex_is_compacted(r):
    if r.get('type') == 'compacted':
        return True
    p = r.get('payload')
    return isinstance(p, dict) and p.get('type') == 'context_compacted'


def codex_index_previews(home):
    previews = {}
    p = home / 'session_index.jsonl'
    try:
        if p.is_symlink() or not p.is_file():
            return previews
        for r in records(p):
            if r and isinstance(r.get('id'), str) and isinstance(r.get('thread_name'), str):
                text = make_preview(r['thread_name'])
                if text:
                    previews[r['id']] = text
    except OSError:
        pass
    return previews


def codex_messages(path, project=None):
    if project is not None:
        res = validate_session_file('codex', Path(path), project, {}, include_messages=True)
        if res.validation_status != 'verified':
            raise ValueError(f'Сесія не підтверджена: {res.validation_status} ({res.validation_reason})')
        return res.messages, res.warnings
    messages = collections.deque(maxlen=MAX_MESSAGES)
    warnings = 0
    for r in records(path):
        if r is None:
            warnings += 1
            continue
        p = r.get('payload')
        if not isinstance(p, dict):
            continue
        if r.get('type') == 'event_msg':
            value = codex_user_event(r)
            if isinstance(value, str) and value.strip():
                add_message(messages, 'user', value)
        elif r.get('type') == 'response_item' and p.get('type') == 'message':
            if p.get('role') == 'assistant':
                add_message(messages, 'assistant', plain_text(p.get('content')))
        elif r.get('type') == 'compacted':
            warnings += 1
    return list(messages), warnings


def agy_index(home):
    workspaces = {}
    internal = set()
    previews = {}
    hist = home / 'history.jsonl'
    try:
        if not hist.is_symlink() and hist.is_file():
            for r in records(hist):
                if not r or not isinstance(r.get('conversationId'), str):
                    continue
                cid = r['conversationId']
                ws = r.get('workspace')
                if isinstance(ws, str) and ws:
                    workspaces.setdefault(cid, []).append(ws)
                disp = r.get('display')
                if isinstance(disp, str) and disp.strip() and not disp.strip().startswith('/'):
                    text = make_preview(disp)
                    if text:
                        previews.setdefault(cid, text)
    except OSError:
        pass
    for file in ('conversation_metadata.json', 'last_conversations.json'):
        try:
            p = home / 'cache' / file
            if p.is_symlink() or not p.is_file() or p.stat().st_size > 32 * 1024 * 1024:
                continue
            data = json.loads(p.read_text(encoding='utf-8-sig'))
            if file.startswith('conversation'):
                for sid, item in (data.get('conversations') or {}).items():
                    if not isinstance(sid, str) or not isinstance(item, dict):
                        continue
                    summary = item.get('summary') if isinstance(item.get('summary'), dict) else {}
                    if item.get('is_internal') is True or summary.get('Internal') is True:
                        internal.add(sid)
                        workspaces.pop(sid, None)
                        previews.pop(sid, None)
                        continue
                    uris = [u for u in (summary.get('WorkspaceURIs') or []) if isinstance(u, str) and u]
                    if uris:
                        workspaces.setdefault(sid, []).extend(uris)
                    title = make_preview(summary.get('Title') or '') or make_preview(summary.get('Preview') or '')
                    if title:
                        previews.setdefault(sid, title)
            elif isinstance(data, dict):
                for cwd, sid in data.items():
                    if isinstance(sid, str) and sid not in internal and isinstance(cwd, str) and cwd:
                        workspaces.setdefault(sid, []).append(cwd)
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    deduped = {}
    for sid, items in workspaces.items():
        seen = []
        for x in items:
            if x not in seen:
                seen.append(x)
        deduped[sid] = seen
    return deduped, internal, previews


def agy_workspace_map(home):
    workspaces, internal, _ = agy_index(home)
    return {sid: items[-1] for sid, items in workspaces.items() if items and sid not in internal}


def agy_record_workspaces(r):
    if isinstance(r.get('cwd'), str) and r['cwd']:
        yield r['cwd']
    paths = r.get('workspacePaths')
    if isinstance(paths, list):
        for x in paths:
            if isinstance(x, str) and x:
                yield x


def agy_messages(path, workspace, project=None):
    if project is not None:
        extra = [workspace] if workspace else []
        res = validate_session_file('agy', Path(path), project, {}, include_messages=True, meta_workspaces=extra)
        if res.validation_status != 'verified':
            raise ValueError(f'Сесія не підтверджена: {res.validation_status} ({res.validation_reason})')
        ws = res.known_workspaces[-1] if res.known_workspaces else workspace
        return ws, res.messages, res.warnings
    messages = collections.deque(maxlen=MAX_MESSAGES)
    warnings = 0
    for r in records(path):
        if r is None:
            warnings += 1
            continue
        for ws in agy_record_workspaces(r):
            workspace = workspace or ws
        if r.get('status') not in (None, 'DONE', 'ERROR', 'CANCELLED'):
            continue
        if r.get('truncated_fields'):
            warnings += 1
        value = r.get('content', '')
        if not isinstance(value, str):
            continue
        if r.get('type') == 'USER_INPUT' and r.get('source', 'USER_EXPLICIT') == 'USER_EXPLICIT':
            match = re.search(r'<USER_REQUEST>(.*?)</USER_REQUEST>', value, re.S)
            add_message(messages, 'user', match.group(1) if match else value)
        elif r.get('type') == 'PLANNER_RESPONSE':
            add_message(messages, 'assistant', value)
    return workspace, list(messages), warnings


def _provider_homes(cfg):
    homes = (cfg or {}).get('history', {})
    c = Path(os.path.expandvars(os.path.expanduser(
        homes.get('codex_home', os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))))))
    a = Path(os.path.expandvars(os.path.expanduser(
        homes.get('agy_home', os.environ.get('AGY_HOME', str(Path.home() / '.gemini/antigravity-cli'))))))
    return c, a


def _safe_open_regular(path: Path, allowed_root: Path | None, stats: ScanStats):
    """Open path once with O_NOFOLLOW after verifying no symlink traversal under allowed_root."""
    try:
        lst = os.lstat(path)
    except OSError:
        return None, None, 'missing_file'
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return None, None, 'not_regular_file'
    if allowed_root is not None:
        try:
            root_real = Path(os.path.realpath(allowed_root))
            cur = path.parent
            while True:
                if cur.is_symlink():
                    return None, None, 'symlink_ancestor'
                try:
                    if os.path.samefile(cur, root_real):
                        break
                except OSError:
                    return None, None, 'invalid_ancestor'
                if cur.parent == cur:
                    break
                cur = cur.parent
            if not Path(os.path.realpath(path)).is_relative_to(root_real):
                return None, None, 'outside_provider_home'
        except OSError:
            return None, None, 'outside_provider_home'
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, None, 'open_denied'
    stats.files_opened += 1
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_dev != lst.st_dev or st.st_ino != lst.st_ino:
            os.close(fd)
            return None, None, 'inode_race_on_open'
    except OSError:
        os.close(fd)
        return None, None, 'fstat_failed'
    return fd, st, ''


def _pread_exact(fd: int, offset: int, length: int, stats: ScanStats) -> bytes:
    if length <= 0:
        return b''
    os.lseek(fd, offset, os.SEEK_SET)
    chunks = []
    rem = length
    while rem > 0:
        data = os.read(fd, min(CHUNK_BYTES, rem))
        if not data:
            break
        stats.bytes_read += len(data)
        chunks.append(data)
        rem -= len(data)
    return b''.join(chunks)


def _digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest() if data else ''


def _hash_fd_range(fd: int, start: int, length: int, stats: ScanStats):
    """Stream exact byte range [start, start + length) into SHA-256 without loading into RAM."""
    h = hashlib.sha256()
    if length <= 0:
        return h, 0
    os.lseek(fd, start, os.SEEK_SET)
    rem = length
    total = 0
    while rem > 0:
        chunk = os.read(fd, min(CHUNK_BYTES, rem))
        if not chunk:
            break
        stats.bytes_read += len(chunk)
        total += len(chunk)
        rem -= len(chunk)
        h.update(chunk)
    stats.prefix_sha_checks += 1
    return h, total


def _stream_fd_lines(fd: int, start_offset: int, limit: int, stats: ScanStats, hasher=None):
    """Yield (record_dict, next_offset) for each '\\n'-terminated line within [start_offset, limit).
    Feeds exact verified record bytes (including line endings) into hasher when provided."""
    os.lseek(fd, start_offset, os.SEEK_SET)
    rem = max(0, limit - start_offset)
    buf = bytearray()
    offset = start_offset
    first_at_zero = (start_offset == 0)
    while rem > 0:
        chunk = os.read(fd, min(CHUNK_BYTES, rem))
        if not chunk:
            break
        stats.bytes_read += len(chunk)
        rem -= len(chunk)
        pos = 0
        while True:
            nl = chunk.find(b'\n', pos)
            if nl < 0:
                buf.extend(chunk[pos:])
                if len(buf) > MAX_LINE:
                    yield ('corrupted', 'line_exceeds_max_line', offset)
                    return
                break
            needed = nl - pos
            if len(buf) + needed > MAX_LINE:
                yield ('corrupted', 'line_exceeds_max_line', offset)
                return
            if buf:
                buf.extend(chunk[pos:nl])
                raw_no_nl = bytes(buf)
                buf.clear()
            else:
                raw_no_nl = chunk[pos:nl]
            line_len = len(raw_no_nl) + 1
            next_offset = offset + line_len
            pos = nl + 1
            raw = raw_no_nl[:-1] if raw_no_nl.endswith(b'\r') else raw_no_nl
            enc = 'utf-8-sig' if first_at_zero else 'utf-8'
            first_at_zero = False
            try:
                obj = json.loads(raw.decode(enc))
            except (UnicodeDecodeError, ValueError):
                yield ('corrupted', 'malformed_json_record', next_offset)
                return
            if not isinstance(obj, dict):
                yield ('corrupted', 'non_object_record', next_offset)
                return
            if hasher is not None:
                hasher.update(raw_no_nl)
                hasher.update(b'\n')
            offset = next_offset
            yield ('record', obj, offset)
    if buf:
        if len(buf) > MAX_LINE:
            yield ('corrupted', 'line_exceeds_max_line', offset)
            return
        yield ('partial_tail', len(buf), offset)


def _stream_zst_fd(fd: int, stats: ScanStats):
    """Stream compressed .zst from an already-verified open file descriptor via stdin."""
    if not shutil.which('zstd'):
        yield ('unavailable', 'zstd_missing', 0)
        return
    os.lseek(fd, 0, os.SEEK_SET)
    dup_fd = os.dup(fd)
    proc = None
    try:
        proc = subprocess.Popen(
            ['zstd', '-dc'],
            stdin=dup_fd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    finally:
        os.close(dup_fd)
    assert proc is not None and proc.stdout is not None
    offset = 0
    first = True
    aborted = False
    try:
        while True:
            line = proc.stdout.readline(MAX_LINE + 1)
            if not line:
                break
            stats.bytes_read += len(line)
            if len(line) > MAX_LINE:
                aborted = True
                yield ('corrupted', 'line_exceeds_max_line', offset)
                return
            if not line.endswith(b'\n'):
                aborted = True
                yield ('incomplete', 'truncated_zst_line', offset)
                return
            offset += len(line)
            raw = line[:-1]
            if raw.endswith(b'\r'):
                raw = raw[:-1]
            try:
                obj = json.loads(raw.decode('utf-8-sig' if first else 'utf-8'))
            except (UnicodeDecodeError, ValueError):
                aborted = True
                yield ('corrupted', 'malformed_json_record', offset)
                return
            first = False
            if not isinstance(obj, dict):
                aborted = True
                yield ('corrupted', 'non_object_record', offset)
                return
            yield ('record', obj, offset)
    finally:
        proc.stdout.close()
        if aborted and proc.poll() is None:
            proc.terminate()
        rc = proc.wait()
    if not aborted and rc != 0:
        yield ('corrupted', 'zstd_decode_error', offset)


def _classify_project_status(structural_status: str, reason: str, known_workspaces: list,
                             resolver: WorkspaceResolver, has_partial_tail: bool = False):
    if structural_status != 'ok':
        return structural_status, reason
    if not known_workspaces:
        return 'unknown', (reason if reason and reason not in ('verified', 'partial_tail', 'foreign_project_workspace', 'session_crossed_workspaces') else 'unknown_workspace')
    resolver.stats.workspace_rechecks += 1
    matches = [resolver.belongs(ws) for ws in known_workspaces]
    if all(matches):
        return 'verified', ('partial_tail' if has_partial_tail else 'verified')
    if any(matches):
        return 'mixed_workspace', 'session_crossed_workspaces'
    return 'foreign_workspace', 'foreign_project_workspace'


def _infer_sid_from_path(provider: str, path: Path) -> str:
    if provider == 'agy':
        cand = path.parent.parent.parent.name
        return cand if SESSION.fullmatch(cand) else ''
    name = path.name
    for suffix in ('.jsonl.zst', '.jsonl'):
        if name.endswith(suffix):
            stem = name[:-len(suffix)]
            if len(stem) >= 36 and SESSION.fullmatch(stem[-36:]):
                return stem[-36:]
    return ''


def validate_session_file(
    provider: str,
    path: Path,
    project,
    cfg: dict | None = None,
    *,
    expected_sid: str = '',
    include_messages: bool = False,
    allowed_root: Path | None = None,
    prev_row=None,
    force_full: bool = False,
    meta_workspaces: list | None = None,
    is_internal_hint: bool = False,
    fallback_preview: str = '',
    resolver: WorkspaceResolver | None = None,
    stats: ScanStats | None = None,
) -> ValidationResult:
    """Validate a single native session file via one O_NOFOLLOW descriptor with TOCTOU retry."""
    st_tracker = stats or ScanStats()
    res_solver = resolver or WorkspaceResolver(project, st_tracker)
    path = Path(path)
    is_zst = str(path).endswith('.zst')
    path_sid = _infer_sid_from_path(provider, path)

    for attempt in range(3):
        fd, st1, open_err = _safe_open_regular(path, allowed_root, st_tracker)
        if fd is None:
            sid_out = expected_sid or path_sid
            return ValidationResult(
                provider, sid_out, path, f'{provider}:0:0', 0, 0, 0, 0, 0,
                'unavailable', 'unavailable', open_err, [], 0, '', '', '', '', 0.0, 0, [],
            )
        try:
            limit = st1.st_size
            src_id = f'{provider}:{st1.st_dev}:{st1.st_ino}'
            act_ts = st1.st_mtime_ns / 1e9
            if is_internal_hint:
                sid_out = expected_sid or path_sid
                return ValidationResult(
                    provider, sid_out, path, src_id, st1.st_dev, st1.st_ino,
                    limit, st1.st_mtime_ns, st1.st_ctime_ns,
                    'internal_subagent', 'internal_subagent', 'agy_internal',
                    [], limit, '', '', '', '', act_ts, 0, [],
                )
            if limit == 0:
                sid_out = expected_sid or path_sid
                return ValidationResult(
                    provider, sid_out, path, src_id, st1.st_dev, st1.st_ino,
                    0, st1.st_mtime_ns, st1.st_ctime_ns,
                    'incomplete', 'incomplete', 'empty_file',
                    [], 0, '', '', '', '', act_ts, 0, [],
                )
            if is_zst and not shutil.which('zstd'):
                sid_out = expected_sid or path_sid
                return ValidationResult(
                    provider, sid_out, path, src_id, st1.st_dev, st1.st_ino,
                    limit, st1.st_mtime_ns, st1.st_ctime_ns,
                    'unavailable', 'unavailable', 'zstd_missing',
                    [], 0, '', '', '', '', act_ts, 0, [],
                )

            # Check whether safe incremental append-only scan is eligible via full [0, verified_offset) SHA-256.
            can_incremental = False
            head_sha = ''
            prefix_hasher = hashlib.sha256()
            if not is_zst:
                prev_prefix = (prev_row['prefix_sha256'] if prev_row is not None and 'prefix_sha256' in prev_row.keys() else '')
                if (
                    prev_row is not None
                    and not force_full
                    and not include_messages
                    and attempt == 0
                    and prev_row['parser_version'] == PARSER_VERSION
                    and prev_row['device'] == st1.st_dev
                    and prev_row['inode'] == st1.st_ino
                    and prev_row['structural_status'] == 'ok'
                    and 0 < prev_row['verified_offset'] <= limit
                    and prev_prefix
                ):
                    vo = prev_row['verified_offset']
                    cand_hasher, hashed_len = _hash_fd_range(fd, 0, vo, st_tracker)
                    if hashed_len == vo and cand_hasher.hexdigest() == prev_prefix:
                        if expected_sid and prev_row['session_id'] != expected_sid:
                            return ValidationResult(
                                provider, prev_row['session_id'], path, src_id,
                                st1.st_dev, st1.st_ino, limit, st1.st_mtime_ns, st1.st_ctime_ns,
                                'corrupted', 'corrupted', 'session_id_replaced',
                                [], 0, '', '', '', '', act_ts, 0, [],
                                actual_stat=(st1.st_dev, st1.st_ino, st1.st_size, st1.st_mtime_ns, st1.st_ctime_ns),
                            )
                        can_incremental = True
                        prefix_hasher = cand_hasher

            if can_incremental:
                st_tracker.incremental_hits += 1
                start_offset = prev_row['verified_offset']
                sid = prev_row['session_id']
                has_meta = True
                known_ws = list(json.loads(prev_row['known_workspaces'] or '[]'))
                for w in (meta_workspaces or ()):
                    if w and w not in known_ws:
                        known_ws.append(w)
                first_prev = prev_row['first_user_preview'] or ''
                last_prev = prev_row['last_user_preview'] or ''
                warnings = max(0, int(prev_row['warnings'] or 0) - (1 if prev_row['validation_reason'] == 'partial_tail' else 0))
            else:
                st_tracker.full_scans += 1
                start_offset = 0
                prefix_hasher = hashlib.sha256()
                sid = path_sid if provider == 'agy' else ''
                has_meta = (provider == 'agy')
                known_ws = []
                for w in (meta_workspaces or ()):
                    if w and w not in known_ws:
                        known_ws.append(w)
                first_prev = ''
                last_prev = ''
                warnings = 0

            messages = collections.deque(maxlen=MAX_MESSAGES)
            verified_offset = start_offset
            structural = 'ok'
            reason = ''
            has_partial_tail = False
            need_full_rescan = False

            stream = _stream_zst_fd(fd, st_tracker) if is_zst else _stream_fd_lines(fd, start_offset, limit, st_tracker, prefix_hasher)
            for kind, payload, next_off in stream:
                if kind in ('corrupted', 'incomplete', 'unavailable'):
                    structural = kind
                    reason = str(payload)
                    break
                if kind == 'partial_tail':
                    has_partial_tail = True
                    warnings += 1
                    break
                r = payload
                verified_offset = next_off
                if provider == 'codex':
                    if can_incremental and (codex_is_compacted(r) or r.get('type') == 'session_meta'):
                        need_full_rescan = True
                        break
                    if r.get('type') == 'session_meta':
                        p = r.get('payload')
                        if not isinstance(p, dict):
                            structural = 'corrupted'
                            reason = 'malformed_session_meta'
                            break
                        rec_sid = p.get('id', '')
                        if not isinstance(rec_sid, str) or not SESSION.fullmatch(rec_sid):
                            structural = 'corrupted'
                            reason = 'invalid_session_id'
                            break
                        if has_meta and sid and rec_sid != sid:
                            structural = 'corrupted'
                            reason = 'conflicting_session_meta'
                            break
                        if path_sid and rec_sid != path_sid:
                            structural = 'corrupted'
                            reason = 'filename_session_id_mismatch'
                            break
                        if expected_sid and rec_sid != expected_sid:
                            structural = 'corrupted'
                            reason = 'session_id_replaced'
                            break
                        if p.get('thread_source') == 'subagent' or (
                            isinstance(p.get('source'), dict) and 'subagent' in p['source']
                        ):
                            structural = 'internal_subagent'
                            reason = 'codex_subagent'
                            sid = rec_sid
                            break
                        init_cwd = p.get('cwd', '')
                        if not isinstance(init_cwd, str) or not init_cwd.strip():
                            structural = 'corrupted'
                            reason = 'missing_initial_cwd'
                            sid = rec_sid
                            break
                        sid = rec_sid
                        has_meta = True
                    for ws in codex_record_workspaces(r):
                        if ws not in known_ws:
                            known_ws.append(ws)
                    u_val = codex_user_event(r)
                    if u_val and u_val.strip():
                        p_txt = make_preview(u_val)
                        if p_txt:
                            if not first_prev:
                                first_prev = p_txt
                            last_prev = p_txt
                        if include_messages:
                            add_message(messages, 'user', u_val)
                    elif include_messages and r.get('type') == 'response_item':
                        p = r.get('payload')
                        if isinstance(p, dict) and p.get('type') == 'message' and p.get('role') == 'assistant':
                            add_message(messages, 'assistant', plain_text(p.get('content')))
                    elif codex_is_compacted(r):
                        warnings += 1
                else:
                    rec_cid = r.get('conversationId') or r.get('conversation_id')
                    if isinstance(rec_cid, str) and rec_cid:
                        if not SESSION.fullmatch(rec_cid):
                            structural = 'corrupted'
                            reason = 'invalid_conversation_id'
                            break
                        if sid and rec_cid != sid:
                            structural = 'corrupted'
                            reason = 'conversation_id_mismatch'
                            break
                        sid = rec_cid
                    if expected_sid and sid and sid != expected_sid:
                        structural = 'corrupted'
                        reason = 'session_id_replaced'
                        break
                    for ws in agy_record_workspaces(r):
                        if ws not in known_ws:
                            known_ws.append(ws)
                    if r.get('status') in (None, 'DONE', 'ERROR', 'CANCELLED'):
                        if r.get('truncated_fields'):
                            warnings += 1
                        val = r.get('content', '')
                        if isinstance(val, str):
                            if r.get('type') == 'USER_INPUT' and r.get('source', 'USER_EXPLICIT') == 'USER_EXPLICIT':
                                m = re.search(r'<USER_REQUEST>(.*?)</USER_REQUEST>', val, re.S)
                                raw_u = m.group(1) if m else val
                                p_txt = make_preview(raw_u)
                                if p_txt:
                                    if not first_prev:
                                        first_prev = p_txt
                                    last_prev = p_txt
                                if include_messages:
                                    add_message(messages, 'user', raw_u)
                            elif include_messages and r.get('type') == 'PLANNER_RESPONSE':
                                add_message(messages, 'assistant', val)

            if need_full_rescan:
                prev_row = None
                force_full = True
                continue

            if structural == 'ok':
                if verified_offset == 0:
                    structural = 'incomplete'
                    reason = 'unfinished_initial_record'
                elif provider == 'codex' and not has_meta:
                    structural = 'corrupted'
                    reason = 'missing_session_meta'
                elif not sid or not SESSION.fullmatch(sid):
                    structural = 'corrupted'
                    reason = 'missing_valid_uuid'
                elif expected_sid and sid != expected_sid:
                    structural = 'corrupted'
                    reason = 'session_id_replaced'

            # Verify descriptor and path stability (TOCTOU / truncation / in-place rewrite).
            st2 = os.fstat(fd)
            try:
                lst2 = os.lstat(path)
            except OSError:
                lst2 = None
            replaced = (
                lst2 is None
                or stat.S_ISLNK(lst2.st_mode)
                or lst2.st_dev != st1.st_dev
                or lst2.st_ino != st1.st_ino
            )
            shrunk = st2.st_size < limit
            mutated_same_size = (
                st2.st_size == st1.st_size
                and (st2.st_mtime_ns != st1.st_mtime_ns or st2.st_ctime_ns != st1.st_ctime_ns)
            )
            if replaced or shrunk or mutated_same_size:
                if attempt < 2:
                    prev_row = None
                    force_full = True
                    continue
                return ValidationResult(
                    provider, sid or expected_sid or path_sid, path, src_id,
                    st1.st_dev, st1.st_ino, st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns,
                    'incomplete', 'incomplete', 'concurrent_modification',
                    known_ws, 0, '', '', first_prev, last_prev, act_ts, warnings, [],
                )

            prefix_sha = ''
            boundary_sha = ''
            if not is_zst and verified_offset > 0:
                prefix_sha = prefix_hasher.hexdigest()
                h_len = min(verified_offset, DIGEST_WINDOW)
                if can_incremental and prev_row['verified_offset'] >= h_len and prev_row['head_sha256']:
                    head_sha = prev_row['head_sha256']
                elif verified_offset <= DIGEST_WINDOW:
                    head_sha = prefix_sha
                else:
                    head_sha = _digest_bytes(_pread_exact(fd, 0, h_len, st_tracker))
                if verified_offset <= DIGEST_WINDOW:
                    boundary_sha = prefix_sha
                else:
                    b_start = max(0, verified_offset - DIGEST_WINDOW)
                    boundary_sha = _digest_bytes(_pread_exact(fd, b_start, verified_offset - b_start, st_tracker))

            if not first_prev and fallback_preview:
                first_prev = fallback_preview
            if not last_prev and first_prev:
                last_prev = first_prev

            v_status, v_reason = _classify_project_status(
                structural, reason, known_ws, res_solver, has_partial_tail
            )
            # If unindexed tail bytes exist (partial trailing line or concurrent append),
            # store mtime_ns=0 so the next catalog lookup runs an incremental tail check.
            stable_complete = (not has_partial_tail and st2.st_size == limit and (is_zst or verified_offset == limit))
            stored_size = limit if is_zst else verified_offset
            stored_mtime = st1.st_mtime_ns if stable_complete else 0
            return ValidationResult(
                provider, sid or expected_sid or path_sid, path, src_id,
                st1.st_dev, st1.st_ino, stored_size, stored_mtime, st1.st_ctime_ns,
                structural, v_status, v_reason, known_ws,
                limit if is_zst else verified_offset,
                head_sha, boundary_sha, first_prev, last_prev, act_ts, warnings,
                list(messages) if include_messages else [],
                prefix_sha256=prefix_sha,
                actual_stat=(st1.st_dev, st1.st_ino, st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns),
            )
        finally:
            os.close(fd)

    return ValidationResult(
        provider, expected_sid or path_sid, path, f'{provider}:0:0', 0, 0, 0, 0, 0,
        'incomplete', 'incomplete', 'retry_exhausted', [], 0, '', '', '', '', 0.0, 0, [],
    )


def _project_bindings(state, resolver: WorkspaceResolver, project_id):
    if state is None:
        return set(), {}, {}
    if project_id is None and resolver.valid:
        from .mcp import same_path
        for row in state.all('SELECT id,path FROM projects'):
            if row['path'] == resolver.root_real or same_path(row['path'], resolver.root_real):
                project_id = row['id']
                break
    other = set()
    same = {}
    conv_tasks = {}
    for row in state.all('''SELECT n.agent,n.session_id,n.conversation_id,c.project_id
            FROM native_sessions n JOIN conversations c ON c.id=n.conversation_id'''):
        key = (row['agent'], row['session_id'])
        if project_id is not None and row['project_id'] != project_id:
            other.add(key)
        elif project_id is not None:
            same[key] = row['conversation_id']
    if same:
        cids = sorted(set(same.values()))
        placeholders = ','.join('?' for _ in cids)
        for row in state.all(
            f'''SELECT t.conversation_id,t.id,t.status FROM tasks t
                JOIN (SELECT conversation_id,max(id) AS max_id FROM tasks
                      WHERE conversation_id IN ({placeholders}) GROUP BY conversation_id) m
                ON t.id=m.max_id''',
            tuple(cids),
        ):
            conv_tasks[row['conversation_id']] = (row['id'], row['status'])
    return other, same, conv_tasks


def _catalog_rows(state, provider: str):
    if state is None:
        return {}
    return {
        row['source_path']: row
        for row in state.all('SELECT * FROM session_catalog WHERE provider=?', (provider,))
    }


def _flush_catalog(state, upserts: list, deletes: list, stats: ScanStats):
    if state is None or (not upserts and not deletes):
        return
    with state.db:
        if deletes:
            state.db.executemany(
                'DELETE FROM session_catalog WHERE provider=? AND source_path=?',
                deletes,
            )
            stats.sqlite_writes += len(deletes)
        if upserts:
            state.db.executemany(
                '''INSERT INTO session_catalog(
                    provider,source_path,session_id,source_identity,device,inode,
                    file_size,mtime_ns,ctime_ns,project_identity,structural_status,
                    known_workspaces,validation_status,validation_reason,verified_offset,
                    prefix_sha256,head_sha256,boundary_sha256,first_user_preview,last_user_preview,
                    last_activity,warnings,parser_version,validated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(provider,source_path) DO UPDATE SET
                    session_id=excluded.session_id,
                    source_identity=excluded.source_identity,
                    device=excluded.device,
                    inode=excluded.inode,
                    file_size=excluded.file_size,
                    mtime_ns=excluded.mtime_ns,
                    ctime_ns=excluded.ctime_ns,
                    project_identity=excluded.project_identity,
                    structural_status=excluded.structural_status,
                    known_workspaces=excluded.known_workspaces,
                    validation_status=excluded.validation_status,
                    validation_reason=excluded.validation_reason,
                    verified_offset=excluded.verified_offset,
                    prefix_sha256=excluded.prefix_sha256,
                    head_sha256=excluded.head_sha256,
                    boundary_sha256=excluded.boundary_sha256,
                    first_user_preview=excluded.first_user_preview,
                    last_user_preview=excluded.last_user_preview,
                    last_activity=excluded.last_activity,
                    warnings=excluded.warnings,
                    parser_version=excluded.parser_version,
                    validated_at=excluded.validated_at''',
                upserts,
            )
            stats.sqlite_writes += len(upserts)


def discover(
    project,
    cfg,
    agent=None,
    include_messages=False,
    *,
    state=None,
    project_id=None,
    statuses=('verified',),
    force_refresh=False,
    authoritative=False,
    search_query='',
    sort_by='time',
):
    """Discover and validate native sessions using the incremental SQLite catalog.
    By default returns only 'verified' sessions exclusively belonging to project."""
    global LAST_SCAN_STATS
    stats = ScanStats()
    LAST_SCAN_STATS = stats
    resolver = WorkspaceResolver(project, stats)
    if not resolver.valid and statuses == ('verified',):
        return []
    wanted = set(VALIDATION_STATUSES if statuses == 'all' else statuses)
    bound_other, bound_same, conv_tasks = _project_bindings(state, resolver, project_id)
    c_home, a_home = _provider_homes(cfg)
    found = []
    now = time.time()

    if agent in (None, 'codex'):
        seen_sids = set()
        seen_paths = set()
        existing = _catalog_rows(state, 'codex')
        upserts = []
        index_previews = None
        sessions_dir = c_home / 'sessions'
        paths = list(sessions_dir.rglob('rollout-*.jsonl')) if sessions_dir.is_dir() else []
        if sessions_dir.is_dir() and shutil.which('zstd'):
            paths += list(sessions_dir.rglob('rollout-*.jsonl.zst'))
        for path in paths:
            sp = str(path)
            seen_paths.add(sp)
            prev = existing.get(sp)
            try:
                lst = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                if 'unavailable' in wanted:
                    found.append(NativeSession(
                        'codex', _infer_sid_from_path('codex', path), path, '', 0.0, [],
                        0, '', None, '', 'unavailable', 'not_regular_file',
                    ))
                continue

            # Warm catalog hit: zero file bytes read when stat + parser_version match,
            # while ALWAYS re-evaluating known_workspaces against live Git topology.
            prev_prefix = (prev['prefix_sha256'] if prev is not None and 'prefix_sha256' in prev.keys() else '')
            if (
                prev is not None
                and not force_refresh
                and not authoritative
                and not include_messages
                and prev['parser_version'] == PARSER_VERSION
                and prev['device'] == lst.st_dev
                and prev['inode'] == lst.st_ino
                and prev['file_size'] == lst.st_size
                and prev['mtime_ns'] == lst.st_mtime_ns
                and prev['ctime_ns'] == lst.st_ctime_ns
                and prev['mtime_ns'] != 0
                and (sp.endswith('.zst') or prev['structural_status'] != 'ok' or bool(prev_prefix))
            ):
                stats.cache_hits += 1
                sid = prev['session_id']
                known_ws = json.loads(prev['known_workspaces'] or '[]')
                structural = prev['structural_status']
                v_status, v_reason = _classify_project_status(
                    structural, prev['validation_reason'], known_ws, resolver, False
                )
                if (
                    prev['project_identity'] != resolver.project_identity
                    or v_status != prev['validation_status']
                    or v_reason != prev['validation_reason']
                ):
                    upserts.append((
                        'codex', sp, sid, prev['source_identity'], prev['device'], prev['inode'],
                        prev['file_size'], prev['mtime_ns'], prev['ctime_ns'],
                        resolver.project_identity, structural, prev['known_workspaces'],
                        v_status, v_reason, prev['verified_offset'], prev_prefix,
                        prev['head_sha256'], prev['boundary_sha256'],
                        prev['first_user_preview'], prev['last_user_preview'],
                        prev['last_activity'], prev['warnings'], PARSER_VERSION, now,
                    ))
                first_prev = prev['first_user_preview']
                last_prev = prev['last_user_preview']
                warnings = prev['warnings']
                modified = prev['last_activity'] or (lst.st_mtime_ns / 1e9)
                messages = []
            else:
                if index_previews is None:
                    index_previews = codex_index_previews(c_home)
                hint_sid = _infer_sid_from_path('codex', path) or (prev['session_id'] if prev else '')
                res = validate_session_file(
                    'codex', path, project, cfg,
                    include_messages=include_messages,
                    allowed_root=c_home,
                    prev_row=prev,
                    force_full=force_refresh,
                    fallback_preview=index_previews.get(hint_sid, ''),
                    resolver=resolver,
                    stats=stats,
                )
                sid = res.sid
                if not res.first_preview and sid and index_previews.get(sid):
                    res.first_preview = index_previews[sid]
                    if not res.last_preview:
                        res.last_preview = res.first_preview
                known_ws = res.known_workspaces
                v_status = res.validation_status
                v_reason = res.validation_reason
                first_prev = res.first_preview
                last_prev = res.last_preview
                warnings = res.warnings
                modified = res.last_activity or (lst.st_mtime_ns / 1e9)
                messages = res.messages
                upserts.append((
                    'codex', sp, sid, res.source_identity, res.device, res.inode,
                    res.file_size, res.mtime_ns, res.ctime_ns,
                    resolver.project_identity, res.structural_status,
                    json.dumps(known_ws, ensure_ascii=False),
                    v_status, v_reason, res.verified_offset,
                    res.prefix_sha256, res.head_sha256, res.boundary_sha256,
                    first_prev, last_prev, modified, warnings, PARSER_VERSION, now,
                ))

            if ('codex', sid) in bound_other and v_status == 'verified':
                v_status = 'foreign_workspace'
                v_reason = 'bound_to_other_project_in_sqlite'
            if v_status not in wanted:
                continue
            if v_status == 'verified' and (not sid or not SESSION.fullmatch(sid) or sid in seen_sids):
                continue
            if sid:
                seen_sids.add(sid)
            ws_norm = (path_norm(known_ws[-1]) or known_ws[-1]) if known_ws else ''
            cid = bound_same.get(('codex', sid))
            tid, tstatus = conv_tasks.get(cid, (None, '')) if cid else (None, '')
            found.append(NativeSession(
                'codex', sid, path, ws_norm, modified, messages, warnings,
                first_prev, cid, last_prev, v_status, v_reason, tid, tstatus, tuple(known_ws),
            ))

        deletes = [('codex', old_p) for old_p in existing if old_p not in seen_paths]
        _flush_catalog(state, upserts, deletes, stats)

    if agent in (None, 'agy'):
        seen_sids = set()
        seen_paths = set()
        existing = _catalog_rows(state, 'agy')
        upserts = []
        meta_ws, internal_ids, meta_previews = agy_index(a_home)
        brain_dir = a_home / 'brain'
        dirs = list(brain_dir.glob('*/.system_generated/logs')) if brain_dir.is_dir() else []
        for directory in dirs:
            sid = directory.parent.parent.name
            if not SESSION.fullmatch(sid):
                continue
            path = directory / 'transcript_full.jsonl'
            if not path.exists() and not path.is_symlink():
                alt = directory / 'transcript.jsonl'
                if alt.exists() or alt.is_symlink():
                    path = alt
            sp = str(path)
            seen_paths.add(sp)
            prev = existing.get(sp)
            is_internal = sid in internal_ids
            ext_ws = meta_ws.get(sid, [])
            try:
                lst = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                if 'unavailable' in wanted:
                    found.append(NativeSession(
                        'agy', sid, path, '', 0.0, [],
                        0, '', None, '', 'unavailable', 'not_regular_file',
                    ))
                continue

            cached_ws = json.loads(prev['known_workspaces'] or '[]') if prev else []
            ext_covered = all(w in cached_ws for w in ext_ws)
            prev_prefix = (prev['prefix_sha256'] if prev is not None and 'prefix_sha256' in prev.keys() else '')
            if (
                prev is not None
                and not force_refresh
                and not authoritative
                and not include_messages
                and not is_internal
                and ext_covered
                and prev['parser_version'] == PARSER_VERSION
                and prev['device'] == lst.st_dev
                and prev['inode'] == lst.st_ino
                and prev['file_size'] == lst.st_size
                and prev['mtime_ns'] == lst.st_mtime_ns
                and prev['ctime_ns'] == lst.st_ctime_ns
                and prev['mtime_ns'] != 0
                and (prev['structural_status'] != 'ok' or bool(prev_prefix))
            ):
                stats.cache_hits += 1
                known_ws = cached_ws
                structural = prev['structural_status']
                v_status, v_reason = _classify_project_status(
                    structural, prev['validation_reason'], known_ws, resolver, False
                )
                if (
                    prev['project_identity'] != resolver.project_identity
                    or v_status != prev['validation_status']
                    or v_reason != prev['validation_reason']
                ):
                    upserts.append((
                        'agy', sp, sid, prev['source_identity'], prev['device'], prev['inode'],
                        prev['file_size'], prev['mtime_ns'], prev['ctime_ns'],
                        resolver.project_identity, structural, prev['known_workspaces'],
                        v_status, v_reason, prev['verified_offset'], prev_prefix,
                        prev['head_sha256'], prev['boundary_sha256'],
                        prev['first_user_preview'], prev['last_user_preview'],
                        prev['last_activity'], prev['warnings'], PARSER_VERSION, now,
                    ))
                first_prev = prev['first_user_preview']
                last_prev = prev['last_user_preview']
                warnings = prev['warnings']
                modified = prev['last_activity'] or (lst.st_mtime_ns / 1e9)
                messages = []
            else:
                res = validate_session_file(
                    'agy', path, project, cfg,
                    expected_sid=sid,
                    include_messages=include_messages,
                    allowed_root=a_home,
                    prev_row=prev if ext_covered and not is_internal else None,
                    force_full=force_refresh or not ext_covered,
                    meta_workspaces=ext_ws,
                    is_internal_hint=is_internal,
                    fallback_preview=meta_previews.get(sid, ''),
                    resolver=resolver,
                    stats=stats,
                )
                known_ws = res.known_workspaces
                v_status = res.validation_status
                v_reason = res.validation_reason
                first_prev = res.first_preview
                last_prev = res.last_preview
                warnings = res.warnings
                modified = res.last_activity or (lst.st_mtime_ns / 1e9)
                messages = res.messages
                upserts.append((
                    'agy', sp, sid, res.source_identity, res.device, res.inode,
                    res.file_size, res.mtime_ns, res.ctime_ns,
                    resolver.project_identity, res.structural_status,
                    json.dumps(known_ws, ensure_ascii=False),
                    v_status, v_reason, res.verified_offset,
                    res.prefix_sha256, res.head_sha256, res.boundary_sha256,
                    first_prev, last_prev, modified, warnings, PARSER_VERSION, now,
                ))

            if ('agy', sid) in bound_other and v_status == 'verified':
                v_status = 'foreign_workspace'
                v_reason = 'bound_to_other_project_in_sqlite'
            if v_status not in wanted:
                continue
            if v_status == 'verified' and sid in seen_sids:
                continue
            seen_sids.add(sid)
            ws_norm = (path_norm(known_ws[-1]) or known_ws[-1]) if known_ws else ''
            cid = bound_same.get(('agy', sid))
            tid, tstatus = conv_tasks.get(cid, (None, '')) if cid else (None, '')
            found.append(NativeSession(
                'agy', sid, path, ws_norm, modified, messages, warnings,
                first_prev, cid, last_prev, v_status, v_reason, tid, tstatus, tuple(known_ws),
            ))

        deletes = [('agy', old_p) for old_p in existing if old_p not in seen_paths]
        _flush_catalog(state, upserts, deletes, stats)

    if search_query:
        needle = search_query.strip().casefold()
        if needle:
            found = [
                s for s in found
                if needle in s.sid.casefold()
                or needle in s.agent.casefold()
                or needle in (s.preview or '').casefold()
                or needle in (s.last_preview or '').casefold()
                or (s.conversation_id is not None and needle in f'#{s.conversation_id}')
            ]

    if sort_by == 'agent':
        return sorted(found, key=lambda s: (s.agent, -s.modified))
    if sort_by == 'dialog':
        return sorted(found, key=lambda s: (s.conversation_id is None, -(s.conversation_id or 0), -s.modified))
    return sorted(found, key=lambda s: s.modified, reverse=True)


def _allowed_root_for_item(item: NativeSession, cfg: dict | None) -> Path | None:
    if not cfg or 'history' not in cfg:
        return None
    c_home, a_home = _provider_homes(cfg)
    return c_home if item.agent == 'codex' else a_home


def read_session(item: NativeSession, project=None, cfg: dict | None = None) -> NativeSession:
    """Re-verify file identity, mandatory metadata, UUID, and all workspaces via single O_NOFOLLOW fd."""
    target_project = project if project is not None else item.workspace
    if not target_project:
        raise ValueError('Невідомий робочий каталог сесії')
    allowed_root = _allowed_root_for_item(item, cfg)
    extra_ws = []
    is_internal = False
    if item.agent == 'agy':
        if cfg and 'history' in cfg:
            _, a_home = _provider_homes(cfg)
        else:
            # Infer agy_home when path is <agy_home>/brain/<sid>/.system_generated/logs/transcript*.jsonl
            parents = item.path.parents
            a_home = parents[4] if len(parents) > 4 and parents[3].name == 'brain' else None
        if a_home and a_home.is_dir():
            m_ws, internal_ids, _ = agy_index(a_home)
            is_internal = item.sid in internal_ids
            extra_ws = m_ws.get(item.sid, [])
        elif item.workspace:
            extra_ws = [item.workspace]
    res = validate_session_file(
        item.agent,
        Path(item.path),
        target_project,
        cfg,
        expected_sid=item.sid,
        include_messages=True,
        allowed_root=allowed_root,
        force_full=True,
        meta_workspaces=extra_ws,
        is_internal_hint=is_internal,
    )
    item.validation_status = res.validation_status
    item.validation_reason = res.validation_reason
    if res.validation_status != 'verified':
        raise ValueError(f'Сесію відхилено ({res.validation_status}: {res.validation_reason})')
    item.messages = res.messages
    item.warnings = res.warnings
    item.workspace = (path_norm(res.known_workspaces[-1]) or res.known_workspaces[-1]) if res.known_workspaces else item.workspace
    item.known_workspaces = tuple(res.known_workspaces)
    item.verified_stat = res.actual_stat
    item._validation_result = res
    if res.first_preview:
        item.preview = res.first_preview
    if res.last_preview:
        item.last_preview = res.last_preview
    return item


def verify_item_stat_unchanged(item: NativeSession) -> bool:
    """Confirm that item.path still points to the exact regular file descriptor stat verified by read_session()."""
    expected = getattr(item, 'verified_stat', ())
    if not expected or len(expected) != 5:
        return True
    try:
        lst = os.lstat(item.path)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return False
    return (lst.st_dev, lst.st_ino, lst.st_size, lst.st_mtime_ns, lst.st_ctime_ns) == expected


def _upsert_validated_catalog(db, project_identity: str, res: ValidationResult):
    db.execute(
        '''INSERT INTO session_catalog(
            provider,source_path,session_id,source_identity,device,inode,
            file_size,mtime_ns,ctime_ns,project_identity,structural_status,
            known_workspaces,validation_status,validation_reason,verified_offset,
            prefix_sha256,head_sha256,boundary_sha256,first_user_preview,last_user_preview,
            last_activity,warnings,parser_version,validated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(provider,source_path) DO UPDATE SET
            session_id=excluded.session_id,
            source_identity=excluded.source_identity,
            device=excluded.device,
            inode=excluded.inode,
            file_size=excluded.file_size,
            mtime_ns=excluded.mtime_ns,
            ctime_ns=excluded.ctime_ns,
            project_identity=excluded.project_identity,
            structural_status=excluded.structural_status,
            known_workspaces=excluded.known_workspaces,
            validation_status=excluded.validation_status,
            validation_reason=excluded.validation_reason,
            verified_offset=excluded.verified_offset,
            prefix_sha256=excluded.prefix_sha256,
            head_sha256=excluded.head_sha256,
            boundary_sha256=excluded.boundary_sha256,
            first_user_preview=excluded.first_user_preview,
            last_user_preview=excluded.last_user_preview,
            last_activity=excluded.last_activity,
            warnings=excluded.warnings,
            parser_version=excluded.parser_version,
            validated_at=excluded.validated_at''',
        (
            res.provider, str(res.path), res.sid, res.source_identity,
            res.device, res.inode, res.file_size, res.mtime_ns, res.ctime_ns,
            project_identity, res.structural_status,
            json.dumps(res.known_workspaces, ensure_ascii=False),
            res.validation_status, res.validation_reason, res.verified_offset,
            res.prefix_sha256, res.head_sha256, res.boundary_sha256,
            res.first_preview, res.last_preview,
            res.last_activity, res.warnings, PARSER_VERSION, time.time(),
        ),
    )


def _write_history_in_tx(db, project_id: int, item: NativeSession, project_identity: str = ''):
    db.execute(
        'DELETE FROM native_history_quarantine WHERE project_id=? AND agent=? AND session_id=?',
        (project_id, item.agent, item.sid),
    )
    res = getattr(item, '_validation_result', None)
    if res is not None and project_identity:
        _upsert_validated_catalog(db, project_identity, res)
    db.execute(
        '''INSERT INTO native_history(project_id,agent,session_id,source_path,modified,messages,warnings)
           VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(project_id,agent,session_id) DO UPDATE SET
               source_path=excluded.source_path,
               modified=excluded.modified,
               messages=excluded.messages,
               warnings=excluded.warnings''',
        (
            project_id, item.agent, item.sid, str(item.path), item.modified,
            json.dumps(item.messages, ensure_ascii=False), item.warnings,
        ),
    )
    source = f'{item.agent}/{item.sid}'
    db.execute('DELETE FROM memory_items WHERE project_id=? AND source=?', (project_id, source))
    db.executemany(
        """INSERT INTO memory_items(project_id,kind,body,source,created,trust)
           VALUES(?,'task_progress',?,?,?,'history')""",
        ((project_id, text, source, item.modified) for _, text in item.messages),
    )


def import_session(state, project, item: NativeSession, cfg: dict | None = None) -> NativeSession:
    """Validate full native file outside SQLite lock, then atomically re-verify stat and persist history."""
    resolver = WorkspaceResolver(project['path'])
    if not resolver.valid:
        raise ValueError('Каталог проєкту недоступний')
    for attempt in range(2):
        read_session(item, project['path'], cfg)
        try:
            with state.db:
                state.db.execute('BEGIN IMMEDIATE')
                if not verify_item_stat_unchanged(item):
                    raise RuntimeError('_stat_race')
                bound = state.one(
                    '''SELECT c.project_id FROM native_sessions n
                       JOIN conversations c ON c.id=n.conversation_id
                       WHERE n.agent=? AND n.session_id=?''',
                    (item.agent, item.sid),
                )
                if bound and bound['project_id'] != project['id']:
                    raise ValueError('Сесія належить іншому проєкту')
                _write_history_in_tx(state.db, project['id'], item, resolver.project_identity)
            return item
        except RuntimeError as exc:
            if str(exc) == '_stat_race' and attempt == 0:
                continue
            raise ValueError('Файл нативної сесії змінився під час імпорту; повторіть команду') from exc
    raise ValueError('Файл нативної сесії змінився під час імпорту; повторіть команду')


def _infer_provider_home_from_source(agent: str, source_path: str) -> Path | None:
    if not source_path:
        return None
    p = Path(source_path)
    marker = 'sessions' if agent == 'codex' else 'brain'
    for anc in p.parents:
        if anc.name == marker and anc.parent != anc:
            return anc.parent
    return None


def _has_authoritative_unavailable_proof(
    state, project_id: int, agent: str, sid: str, resolver: WorkspaceResolver, allow_explicit_untracked: bool
) -> tuple[bool, str, str]:
    """Conservative ownership proof when local provider file is missing (e.g. post-compaction cleanup).
    Never treats mere absence of conflicting data as proof of workspace ownership."""
    q = state.one(
        'SELECT status,reason FROM native_history_quarantine WHERE agent=? AND session_id=? ORDER BY quarantined_at DESC LIMIT 1',
        (agent, sid),
    )
    if q:
        return False, q['status'], f"quarantined:{q['reason']}"

    cat_rows = state.all(
        'SELECT validation_status,validation_reason,structural_status,known_workspaces FROM session_catalog WHERE provider=? AND session_id=?',
        (agent, sid),
    )
    cat_verified = False
    for crow in cat_rows:
        if crow['validation_status'] != 'verified' or crow['structural_status'] != 'ok':
            return False, crow['validation_status'], crow['validation_reason'] or 'catalog_unverified'
        kws = json.loads(crow['known_workspaces'] or '[]')
        if not kws or not all(resolver.belongs(w) for w in kws):
            return False, 'foreign_workspace', 'catalog_workspace_mismatch'
        cat_verified = True

    if cat_verified:
        return True, 'unavailable', 'verified_catalog_provenance'

    ran_in_project = state.one(
        '''SELECT 1 FROM runs r
           JOIN tasks t ON t.id=r.task_id
           JOIN native_sessions ns ON ns.id=r.native_id
           WHERE t.project_id=? AND ns.agent=? AND ns.session_id=? LIMIT 1''',
        (project_id, agent, sid),
    )
    if ran_in_project:
        return True, 'unavailable', 'verified_run_provenance'

    imported_in_project = state.one(
        '''SELECT source_path FROM native_history
           WHERE project_id=? AND agent=? AND session_id=?''',
        (project_id, agent, sid),
    )
    if imported_in_project:
        sp = imported_in_project['source_path']
        if not sp or (not Path(sp).exists() and not Path(sp).is_symlink()):
            return True, 'unavailable', 'verified_import_provenance'

    manual_attached = state.one(
        '''SELECT 1 FROM events e JOIN tasks t ON t.id=e.task_id
           WHERE t.project_id=? AND e.kind='manual_session_attach'
           AND e.detail LIKE ? LIMIT 1''',
        (project_id, f'%"{sid}"%'),
    )
    if allow_explicit_untracked or manual_attached:
        return True, 'unavailable', 'explicit_manual_attach'

    return False, 'unavailable', 'no_ownership_proof'


def verify_native_resume(
    state,
    project_id: int,
    cwd: str,
    cfg: dict | None,
    agent: str,
    sid: str,
    *,
    allow_explicit_untracked: bool = False,
):
    """Authoritatively re-verify a native session UUID before native resume, failover, or context assembly.
    Policy:
      - verified: allowed
      - foreign_workspace, mixed_workspace, corrupted, internal_subagent, unknown, revalidation_required: forbidden
      - incomplete: forbidden without confirmation (returns False, 'incomplete')
      - unavailable: allowed ONLY with independent authoritative ownership proof (never from mere absence of conflict)."""
    if not sid or not SESSION.fullmatch(sid):
        return False, 'corrupted', 'invalid_session_id', None
    bound = state.one(
        '''SELECT c.project_id FROM native_sessions n
           JOIN conversations c ON c.id=n.conversation_id
           WHERE n.agent=? AND n.session_id=?''',
        (agent, sid),
    )
    if bound and bound['project_id'] != project_id:
        return False, 'foreign_workspace', 'bound_to_other_project_in_sqlite', None

    resolver = WorkspaceResolver(cwd)
    if not resolver.valid:
        return False, 'unavailable', 'project_root_unavailable', None

    effective_cfg = dict(cfg or {})
    known_src_row = state.one(
        'SELECT source_path FROM native_history WHERE project_id=? AND agent=? AND session_id=?',
        (project_id, agent, sid),
    ) or state.one(
        'SELECT source_path FROM session_catalog WHERE provider=? AND session_id=?',
        (agent, sid),
    )
    known_src = known_src_row['source_path'] if known_src_row else ''
    if 'history' not in effective_cfg and known_src:
        inferred_home = _infer_provider_home_from_source(agent, known_src)
        if inferred_home is not None:
            key = 'codex_home' if agent == 'codex' else 'agy_home'
            effective_cfg['history'] = {key: str(inferred_home)}

    c_home, a_home = _provider_homes(effective_cfg)
    if agent == 'codex':
        sessions_dir = c_home / 'sessions'
        candidates = []
        if sessions_dir.is_dir():
            candidates = list(sessions_dir.rglob(f'rollout-*-{sid}.jsonl'))
            if shutil.which('zstd'):
                candidates += list(sessions_dir.rglob(f'rollout-*-{sid}.jsonl.zst'))
            if not candidates and known_src and (Path(known_src).exists() or Path(known_src).is_symlink()):
                candidates = [Path(known_src)]
            if not candidates:
                for p in sessions_dir.rglob('rollout-*.jsonl'):
                    if codex_meta(p).get('id') == sid:
                        candidates.append(p)
                        break
        elif known_src and (Path(known_src).exists() or Path(known_src).is_symlink()):
            candidates = [Path(known_src)]

        if not candidates:
            ok_unavail, u_status, u_reason = _has_authoritative_unavailable_proof(
                state, project_id, 'codex', sid, resolver, allow_explicit_untracked
            )
            return ok_unavail, u_status, u_reason, None

        def _mtime_key(p: Path) -> int:
            try:
                return p.lstat().st_mtime_ns
            except OSError:
                return 0

        path = max(candidates, key=_mtime_key)
        prev = state.one(
            'SELECT * FROM session_catalog WHERE provider=? AND source_path=?',
            ('codex', str(path)),
        )
        res = validate_session_file(
            'codex', path, cwd, effective_cfg,
            expected_sid=sid,
            allowed_root=c_home,
            prev_row=prev,
            resolver=resolver,
        )
        if state.db.in_transaction:
            _upsert_validated_catalog(state.db, resolver.project_identity, res)
        else:
            with state.db:
                _upsert_validated_catalog(state.db, resolver.project_identity, res)
        if res.validation_status == 'verified':
            ws = (path_norm(res.known_workspaces[-1]) or res.known_workspaces[-1]) if res.known_workspaces else cwd
            item = NativeSession('codex', sid, path, ws, res.last_activity, [], res.warnings,
                                 res.first_preview, None, res.last_preview, res.validation_status, res.validation_reason)
            return True, 'verified', res.validation_reason, item
        return False, res.validation_status, res.validation_reason, None

    # Antigravity (agy)
    meta_ws, internal_ids, meta_previews = agy_index(a_home)
    if sid in internal_ids:
        return False, 'internal_subagent', 'agy_internal', None
    ext_ws = meta_ws.get(sid, [])
    log_dir = a_home / 'brain' / sid / '.system_generated' / 'logs'
    path = log_dir / 'transcript_full.jsonl'
    if not path.exists() and not path.is_symlink():
        path = log_dir / 'transcript.jsonl'
    if not path.exists() and not path.is_symlink() and known_src and (Path(known_src).exists() or Path(known_src).is_symlink()):
        path = Path(known_src)
    if not path.exists() and not path.is_symlink():
        if ext_ws:
            matches = [resolver.belongs(w) for w in ext_ws]
            if not all(matches):
                status = 'mixed_workspace' if any(matches) else 'foreign_workspace'
                return False, status, 'agy_metadata_workspace_conflict', None
        ok_unavail, u_status, u_reason = _has_authoritative_unavailable_proof(
            state, project_id, 'agy', sid, resolver, allow_explicit_untracked
        )
        return ok_unavail, u_status, u_reason, None
    prev = state.one(
        'SELECT * FROM session_catalog WHERE provider=? AND source_path=?',
        ('agy', str(path)),
    )
    res = validate_session_file(
        'agy', path, cwd, effective_cfg,
        expected_sid=sid,
        allowed_root=a_home,
        prev_row=prev,
        meta_workspaces=ext_ws,
        fallback_preview=meta_previews.get(sid, ''),
        resolver=resolver,
    )
    if state.db.in_transaction:
        _upsert_validated_catalog(state.db, resolver.project_identity, res)
    else:
        with state.db:
            _upsert_validated_catalog(state.db, resolver.project_identity, res)
    if res.validation_status == 'verified':
        ws = (path_norm(res.known_workspaces[-1]) or res.known_workspaces[-1]) if res.known_workspaces else cwd
        item = NativeSession('agy', sid, path, ws, res.last_activity, [], res.warnings,
                             res.first_preview, None, res.last_preview, res.validation_status, res.validation_reason)
        return True, 'verified', res.validation_reason, item
    return False, res.validation_status, res.validation_reason, None


def quarantine_native_session(state, project_id: int, agent: str, sid: str, status: str, reason: str):
    """Quarantine tainted native history and archive its FTS5 memory_items without deleting user requirements."""
    now = time.time()
    source = f'{agent}/{sid}'

    def _apply(db):
        db.execute(
            '''INSERT INTO native_history_quarantine(project_id,agent,session_id,status,reason,quarantined_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(project_id,agent,session_id) DO UPDATE SET
                   status=excluded.status,
                   reason=excluded.reason,
                   quarantined_at=excluded.quarantined_at''',
            (project_id, agent, sid, status, reason, now),
        )
        db.execute(
            "UPDATE memory_items SET active=0 WHERE project_id=? AND source=? AND trust='history'",
            (project_id, source),
        )

    if state.db.in_transaction:
        _apply(state.db)
    else:
        with state.db:
            _apply(state.db)


def revalidate_project_history(state, project_id: int, cwd: str | None = None, cfg: dict | None = None) -> list:
    """Authoritatively re-verify all active imported native sources for project_id before context/FTS5/handoff use.
    Quarantines any source that is no longer valid so neither native_history nor memory_fts leaks foreign content."""
    rows = state.all(
        '''SELECT h.agent,h.session_id FROM native_history h
           WHERE h.project_id=?
           AND NOT EXISTS(
               SELECT 1 FROM native_history_quarantine q
               WHERE q.project_id=h.project_id AND q.agent=h.agent AND q.session_id=h.session_id
           )''',
        (project_id,),
    )
    mem_sources = state.all(
        """SELECT DISTINCT source FROM memory_items
           WHERE project_id=? AND active=1 AND trust='history' AND source LIKE '%/%'""",
        (project_id,),
    )
    targets = {(r['agent'], r['session_id']) for r in rows}
    for m in mem_sources:
        ag, _, s = m['source'].partition('/')
        if ag in ('codex', 'agy') and SESSION.fullmatch(s):
            targets.add((ag, s))
    if not targets:
        return []
    if not cwd:
        proj = state.one('SELECT path FROM projects WHERE id=?', (project_id,))
        cwd = proj['path'] if proj else ''
    if not cwd:
        return []
    effective_cfg = cfg if cfg is not None else state.storage_config()
    quarantined = []
    for ag, sid in sorted(targets):
        ok, v_status, v_reason, _ = verify_native_resume(state, project_id, cwd, effective_cfg, ag, sid)
        if not ok:
            quarantine_native_session(state, project_id, ag, sid, v_status, v_reason)
            quarantined.append((ag, sid, v_status, v_reason))
    return quarantined
