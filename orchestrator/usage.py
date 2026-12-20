"""Display-only metering and coordinated single-flight read-only probes.
No runtime routing decisions, no OAuth token extraction, and no model turns."""
import contextlib
from dataclasses import asdict, dataclass
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import threading
import time

from . import __version__
from .events import clean, terminal
from .failover import standard
from .state import private_dir
from .quota import parse_usage, parse_usage_table, strip_agy_startup
from .mcp import atomic_json
from .processes import track, terminate


CACHE_VERSION = 4


@dataclass(frozen=True)
class ProbeResult:
    raw_data: str
    observed_at: float
    attempted_at: float
    scope: str
    source: str
    from_cache: bool
    status: str = 'ok'


@dataclass(frozen=True)
class UsageSnapshot:
    provider: str
    family: str
    window: str
    remaining_percent: float | None
    reset_at: float | None
    observed_at: float
    expires_at: float
    source: str
    quality: str = 'reported'
    scope: str = 'current CLI account'

    @property
    def used_percent(self):
        return None if self.remaining_percent is None else 100 - self.remaining_percent

    def status(self, now):
        if self.quality in ('disabled', 'unsupported', 'unknown'):
            return self.quality
        if self.remaining_percent is None:
            return 'unknown'
        if not self.observed_at <= now < self.expires_at or (self.reset_at and now >= self.reset_at):
            return 'stale'
        return 'exhausted' if self.remaining_percent == 0 else 'fresh'


def _stat_tag(path: Path) -> str:
    """Stat link and target, never read credential contents."""
    def tag(st):
        return f'{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}'
    try:
        link = tag(path.lstat())
        return link + ':' + tag(path.stat()) if path.is_symlink() else link
    except OSError:
        return 'absent'


def _probe_env(spec):
    # The main CLI uses env_for(spec). history.*_home is a read-only
    # transcript location, not an authorization or profile override.
    from .engine import env_for
    return env_for(spec or {})


def account_scope(provider: str, cfg: dict | None) -> tuple[str, str]:
    """Conservative stat/config fingerprint of the actual CLI environment."""
    spec = ((cfg or {}).get('agents') or {}).get(provider) or {}
    env = _probe_env(spec)
    h = hashlib.sha256()
    h.update(provider.encode())
    h.update(json.dumps(spec.get('command', [provider]), sort_keys=True).encode())
    h.update(json.dumps(spec.get('extra_args', []), sort_keys=True).encode())
    # Effective paths, not arbitrary history roots; keep values out of cache.
    for k in sorted(set(spec.get('env') or {}) | {'HOME', 'PATH', 'CODEX_HOME', 'AGY_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME'}):
        h.update(json.dumps([k, env.get(k)], ensure_ascii=False).encode())
    home = Path(env.get('HOME') or str(Path.home()))
    if provider == 'codex':
        paths = [Path(env.get('CODEX_HOME') or home / '.codex') / name
                 for name in ('auth.json', 'config.toml', 'config.json')]
    else:
        a_home = Path(env.get('AGY_HOME') or home / '.gemini/antigravity-cli')
        paths = [a_home / name for name in ('settings.json', 'accounts.json', 'oauth_creds.json', 'google_accounts.json')]
        paths += [parent / name for parent in {a_home.parent, home / '.gemini'}
                  for name in ('oauth_creds.json', 'google_accounts.json')]
    for path in sorted(paths):
        h.update(f'|{path}:{_stat_tag(path)}'.encode())
    digest = h.hexdigest()[:16]
    return digest, f'profile:{digest[:10]} (stat/config, unverified account)'


def _codex_probe_env_and_args(spec: dict | None, cfg: dict | None) -> tuple[dict, list[str]]:
    """Build sanitized Codex CLI environment (honoring configured CODEX_HOME) and compatible global profile flags.
    Never forwards exec-only flags to `codex app-server`."""
    spec = spec or {'command': ['codex'], 'extra_args': [], 'env': {}}
    env = _probe_env(spec)
    global_args: list[str] = []
    extra = list(spec.get('extra_args') or [])
    i = 0
    while i < len(extra):
        arg = extra[i]
        if arg in ('-p', '--profile', '-c', '--config') and i + 1 < len(extra):
            global_args.extend([arg, extra[i + 1]])
            i += 2
            continue
        if arg.startswith(('--profile=', '--config=', '-c=')):
            global_args.append(arg)
        i += 1
    return env, global_args


def codex_limits(cmd, timeout=10, stop_event: threading.Event | None = None, *,
                 env: dict | None = None, global_args: list[str] | None = None,
                 catalog=False, cwd=None):
    """Bounded JSONL handshake; drain stderr independently, never forward lock FDs."""
    argv = [cmd[0], *cmd[1:], *(global_args or []), 'app-server', '--listen', 'stdio://']
    proc = subprocess.Popen(argv, cwd=cwd or Path.home(), env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, close_fds=True)
    track(proc)
    end = time.monotonic() + timeout
    pending = bytearray()
    diagnostics = bytearray()
    max_frame = 1048576
    stage = 'initialize'
    def diagnostic(reason):
        # Do not propagate arbitrary provider stderr, which may contain private
        # content. Emit only a bounded, allowlisted diagnostic classification.
        text = diagnostics.decode('utf-8', 'replace')
        category = ('; authentication failed' if re.search(
            r'(?i)unauthenticated|authentication (?:failed|required)|invalid api key|not logged in|\bHTTP 401\b', text)
            else '; stderr received' if text else '')
        return f'App Server {stage}: {reason}; exit={proc.poll()}{category}'
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ, 'stdout')
            sel.register(proc.stderr, selectors.EVENT_READ, 'stderr')
            stdout_open = True
            def drain(wait):
                nonlocal stdout_open
                for key, _ in sel.select(wait):
                    chunk = os.read(key.fd, 32768)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        if key.data == 'stdout':
                            stdout_open = False
                        continue
                    if key.data == 'stderr':
                        diagnostics.extend(chunk)
                        del diagnostics[:-16384]
                    else:
                        pending.extend(chunk)
                        if len(pending) > max_frame + 32768:
                            raise ValueError(diagnostic('frame too large'))
            def request(method, num=None, params=None):
                nonlocal stage
                stage = method
                if stop_event is not None and stop_event.is_set():
                    raise TimeoutError(diagnostic('stopped'))
                data = dict(method=method, params=params or {})
                if num is not None:
                    data['id'] = num
                try:
                    proc.stdin.write(json.dumps(data).encode() + b'\n')
                    proc.stdin.flush()
                except BrokenPipeError:
                    drain(0)
                    raise ValueError(diagnostic('stdin closed')) from None
                if num is None:
                    return None
                while time.monotonic() < end:
                    if stop_event is not None and stop_event.is_set():
                        raise TimeoutError(diagnostic('stopped'))
                    if b'\n' not in pending:
                        if len(pending) > max_frame:
                            raise ValueError(diagnostic('frame too large'))
                        if not stdout_open:
                            drain(0)
                            raise ValueError(diagnostic('EOF before response'))
                        drain(min(.05, max(0.0, end - time.monotonic())))
                        continue
                    line, _, rest = pending.partition(b'\n')
                    pending[:] = rest
                    if len(line) > max_frame:
                        raise ValueError(diagnostic('frame too large'))
                    try:
                        msg = json.loads(line)
                    except (ValueError, UnicodeError):
                        raise ValueError(diagnostic('invalid JSON')) from None
                    if not isinstance(msg, dict):
                        raise ValueError(diagnostic('invalid JSON-RPC object'))
                    if msg.get('id') != num:
                        continue
                    if 'error' in msg:
                        err = msg['error']
                        code = err.get('code') if isinstance(err, dict) else None
                        raise ValueError(diagnostic(f'JSON-RPC error code={code if type(code) is int else "unknown"}'))
                    if not isinstance(msg.get('result'), dict):
                        raise ValueError(diagnostic('invalid result'))
                    return msg['result']
                raise TimeoutError(diagnostic('timeout'))
            request('initialize', 1, {'clientInfo': dict(name='ai_orchestrator', version=__version__)})
            request('initialized')
            if catalog:
                # Read-only metadata only; never start a thread or turn.
                rows = []
                cursor = None
                seen = set()
                for page in range(8):
                    params = {'limit': 50, 'includeHidden': False}
                    if cursor is not None: params['cursor'] = cursor
                    result = request('model/list', 2 + page, params)
                    data = result.get('data')
                    if not isinstance(data, list) or len(data) > 50:
                        raise ValueError(diagnostic('invalid model catalog'))
                    rows.extend(data)
                    cursor = result.get('nextCursor')
                    if cursor is None: break
                    if not isinstance(cursor, str) or not cursor or len(cursor) > 1024 or cursor in seen:
                        raise ValueError(diagnostic('invalid model cursor'))
                    seen.add(cursor)
                else: raise ValueError(diagnostic('catalog page limit'))
                effective = request('config/read', 20, {'includeLayers': False, 'cwd': str(cwd or Path.home())}).get('config')
                if not isinstance(effective, dict):
                    raise ValueError(diagnostic('invalid effective config'))
                # Never return or persist the full config (may contain credentials).
                return {'data': rows, 'configured_model': effective.get('model'),
                        'configured_effort': effective.get('model_reasoning_effort')}
            result = request('account/rateLimits/read', 2).get('rateLimits')
            if not isinstance(result, dict):
                raise ValueError(diagnostic('missing rateLimits'))
            return result
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                with contextlib.suppress(OSError):
                    pipe.close()
        terminate(proc, .2)


def _run_readonly_cli(argv: list[str], env: dict | None = None, cwd=None, timeout: float = 10.0,
                      stop_event: threading.Event | None = None) -> tuple[int, str, str]:
    """Run a short read-only CLI command in its own session with close_fds=True and fast cancellation."""
    proc = subprocess.Popen(
        argv,
        cwd=cwd or Path.home(),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
    )
    track(proc)
    end = time.monotonic() + timeout
    out_chunks = []
    err_chunks = []
    try:
        assert proc.stdout is not None and proc.stderr is not None
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            sel.register(proc.stderr, selectors.EVENT_READ)
            while sel.get_map():
                if stop_event is not None and stop_event.is_set():
                    raise TimeoutError('CLI probe stopped')
                rem = end - time.monotonic()
                if rem <= 0:
                    raise TimeoutError('CLI probe timeout')
                events = sel.select(min(0.05, rem))
                for key, _ in events:
                    chunk = os.read(key.fd, 32768)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    if key.fileobj is proc.stdout:
                        out_chunks.append(chunk)
                        if sum(len(x) for x in out_chunks) > 2 * 1024 * 1024:
                            raise ValueError('CLI probe output overflow')
                    else:
                        err_chunks.append(chunk)
                        if sum(len(x) for x in err_chunks) > 512 * 1024:
                            err_chunks = err_chunks[-4:]
        rc = proc.wait(timeout=max(0.1, end - time.monotonic()))
        return rc, b''.join(out_chunks).decode('utf-8', 'replace'), b''.join(err_chunks).decode('utf-8', 'replace')
    finally:
        if proc.stdout:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        if proc.stderr:
            with contextlib.suppress(OSError):
                proc.stderr.close()
        terminate(proc, .2)


def shared_agy_usage(root: Path | None, spec: dict | None = None, cwd=None, timeout: float = 12.0,
                     stop_event: threading.Event | None = None, coalesce_seconds: float = 4.0,
                     *, cfg: dict | None = None) -> ProbeResult:
    """Single-flight read-only agy usage fetcher shared across UI Monitor and routing probes.
    Preserves authentic provider observed_at across coalesced cache hits and never passes lock_fds."""
    spec = spec or ((cfg or {}).get('agents') or {}).get('agy') or {'command': ['agy'], 'extra_args': [], 'env': {}}
    cmd = list(spec.get('command') or ['agy'])
    cmd[0] = os.path.expanduser(cmd[0])
    env = _probe_env(spec)
    scope_cfg = {'agents': {'agy': spec}}
    scope_id, _ = account_scope('agy', scope_cfg)

    def check_diagnostics(stderr, operation):
        unexpected = strip_agy_startup(stderr)
        if re.search(r'(?im)^\s*(?:error[: ]|fatal[: ]|E\d{4}\s)', unexpected):
            raise ValueError(f'agy {operation}: unexpected stderr error')

    def _fetch_raw() -> tuple[str, str, float]:
        table_fallback = None
        rc_h, out_h, err_h = _run_readonly_cli([*cmd, '--help'], env=env, cwd=cwd, timeout=timeout, stop_event=stop_event)
        if rc_h == 0:
            check_diagnostics(err_h, 'help')
        if rc_h == 0 and re.search(r'^\s*usage\s+', strip_agy_startup(out_h) + "\n" + strip_agy_startup(err_h), re.M):
            rc_u, out_u, err_u = _run_readonly_cli([*cmd, 'usage', '--json'], env=env, cwd=cwd, timeout=timeout, stop_event=stop_event)
            if rc_u != 0:
                # Only fall back for an explicitly unsupported --json option.
                # The advertised `usage` command itself is read-only.
                diagnostic = strip_agy_startup(err_u + '\n' + out_u)
                if not re.search(r'(?i)(?:unknown|unrecognized|unexpected|invalid|unsupported) (?:flag|option|argument)[^\n]*--json', diagnostic):
                    raise ValueError(f'agy usage exit={rc_u}')
                rc_u, out_u, err_u = _run_readonly_cli([*cmd, 'usage'], env=env, cwd=cwd, timeout=timeout, stop_event=stop_event)
                if rc_u != 0:
                    raise ValueError(f'agy usage exit={rc_u}')
            check_diagnostics(err_u, 'usage')
            raw = strip_agy_startup(out_u)
            try:
                if parse_usage(raw):
                    return raw, 'agy usage --json', time.time()
            except ValueError:
                pass
            table = parse_usage_table(raw)
            table_fallback = (json.dumps(table), 'agy usage table (rounded)', time.time())
            # Prefer the verified 1.5.25 structured command if available.
            # The human table is a display-only fallback.
        rc_v, out_v, err_v = _run_readonly_cli([*cmd, '--version'], env=env, cwd=cwd, timeout=timeout, stop_event=stop_event)
        if rc_v == 0:
            check_diagnostics(err_v, 'version')
        if rc_v == 0 and re.search(r'^\s*(?:agy\s+)?1\.5\.25\s*$', strip_agy_startup(out_v) or strip_agy_startup(err_v), re.M):
            rc_u, out_u, err_u = _run_readonly_cli(
                [*cmd, '-p', '/usage', '--output-format', 'json'],
                env=env, cwd=cwd, timeout=timeout, stop_event=stop_event,
            )
            if rc_u != 0:
                # A successful direct table is still a valid display-only
                # observation, even if the structured legacy probe failed.
                if table_fallback is not None: return table_fallback
                raise ValueError(f'agy /usage exit={rc_u}')
            check_diagnostics(err_u, '/usage')
            out_u = strip_agy_startup(out_u)
            parsed = json.loads(out_u)
            if (not isinstance(parsed, dict) or type(parsed.get('num_turns')) is not int
                    or parsed['num_turns'] != 0 or not isinstance(parsed.get('command'), dict)
                    or parsed['command'].get('name') != 'usage'):
                raise ValueError('Unexpected agy response')
            if not parse_usage(out_u) and table_fallback is not None:
                return table_fallback
            return out_u, 'agy -p /usage', time.time()
        if table_fallback is not None:
            return table_fallback
        raise NotImplementedError('agy usage unsupported for this version')

    attempted_at = time.time()
    if root is None:
        stdout, src, obs = _fetch_raw()
        if not parse_usage(stdout):
            raise ValueError('No limits')
        if account_scope('agy', scope_cfg)[0] != scope_id:
            raise ValueError('agy profile changed during probe')
        return ProbeResult(stdout, obs, attempted_at, scope_id, src, False, 'ok')

    probe_dir = private_dir(Path(root) / 'usage-probe')
    cache_file = probe_dir / 'agy-raw.json'
    with (probe_dir / 'agy.lock').open('a') as lock_f:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if stop_event is not None and stop_event.is_set():
                    raise TimeoutError('agy probe stopped')
                if time.monotonic() >= deadline:
                    raise TimeoutError('agy probe lock timeout')
                time.sleep(0.03)
        now_check = time.time()
        if account_scope('agy', scope_cfg)[0] != scope_id:
            raise ValueError('agy profile changed while waiting for probe')
        try:
            cached = json.loads(cache_file.read_text(encoding='utf-8'))
            obs_cached = cached.get('observed_at')
            if (
                cached.get('cache_version') == CACHE_VERSION
                and cached.get('scope') == scope_id
                and type(obs_cached) in (int, float)
                and 0 <= now_check - obs_cached < coalesce_seconds
                and isinstance(cached.get('stdout'), str)
            ):
                return ProbeResult(
                    cached['stdout'],
                    float(obs_cached),
                    now_check,
                    scope_id,
                    str(cached.get('source') or 'agy /usage'),
                    True,
                    'ok',
                )
        except (OSError, ValueError, TypeError):
            pass
        attempt_ts = time.time()
        stdout, src, observed_at = _fetch_raw()
        if not parse_usage(stdout):
            raise ValueError('No limits')
        if account_scope('agy', scope_cfg)[0] != scope_id:
            raise ValueError('agy profile changed during probe')
        try:
            atomic_json(cache_file, {
                'cache_version': CACHE_VERSION,
                'scope': scope_id,
                'observed_at': observed_at,
                'attempted_at': attempt_ts,
                'source': src,
                'stdout': stdout,
            })
        except OSError:
            pass
        return ProbeResult(stdout, observed_at, attempt_ts, scope_id, src, False, 'ok')


def snapshots(provider, data, now, ttl, scope='current CLI account'):
    def window(family, name, remaining, reset, source, quality='reported'):
        return UsageSnapshot(
            provider, family, name, remaining,
            reset if type(reset) in (int, float) and 0 < reset < 1e11 else None,
            now, now + ttl, source, quality, scope,
        )
    if provider == 'codex':
        for key in ('primary', 'secondary'):
            w = data.get(key) or {}
            n = w.get('windowDurationMins')
            name = {300: '5h', 10080: 'weekly'}.get(n, f'{n}m' if type(n) is int else key)
            used = w.get('usedPercent')
            if type(used) in (float, int) and 0 <= used <= 100:
                yield window('Codex', name, 100 - used, w.get('resetsAt'), 'account/rateLimits/read')
    else:
        for family, windows in parse_usage(data):
            if family not in ('Gemini Models', 'Claude and GPT models'):
                continue
            for name, w in windows.items():
                f = w['remaining']
                yield window(
                    family, name, None if f is None else f * 100, w['reset'],
                    'agy remaining_fraction/reset_time', 'disabled' if w.get('disabled') else 'unknown' if f is None else 'reported',
                )


def probe(provider, ttl, cfg=None, root=None, stop_event=None):
    scope_id, scope_lbl = account_scope(provider, cfg)
    spec = ((cfg or {}).get('agents') or {}).get(provider) or {'command': [provider]}
    cmd = list(spec.get('command') or [provider])
    cmd[0] = os.path.expanduser(cmd[0])
    if provider == 'codex':
        env, global_args = _codex_probe_env_and_args(spec, cfg)
        data = codex_limits(cmd, stop_event=stop_event, env=env, global_args=global_args)
        obs_at = time.time()
    else:
        res = shared_agy_usage(root, spec, stop_event=stop_event, cfg=cfg)
        raw = res.raw_data if isinstance(res, ProbeResult) else res
        obs_at = res.observed_at if isinstance(res, ProbeResult) else time.time()
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
    if account_scope(provider, cfg)[0] != scope_id:
        raise ValueError('CLI profile changed during probe')
    rows = list(snapshots(provider, data, obs_at, ttl, scope=scope_lbl))
    if provider == 'agy' and isinstance(res, ProbeResult) and res.source == 'agy usage table (rounded)':
        from dataclasses import replace
        rows = [replace(r, source=res.source, quality='rounded' if r.quality == 'reported' else r.quality) for r in rows]
    if not rows:
        raise ValueError('No limits')
    return rows


def _parse_iso_ts(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def context_state(records) -> tuple[dict, bool]:
    """Return (latest_post_compaction_sample, compacted_since_last_sample).
    Never equates cumulative total_token_usage with current context window occupancy."""
    result = {}
    compacted_after = False
    for record in records:
        if not isinstance(record, dict):
            continue
        p = record.get('payload') or {}
        if not isinstance(p, dict):
            continue
        if record.get('type') == 'compacted' or p.get('type') == 'context_compacted':
            result = {}
            compacted_after = True
        elif p.get('type') == 'token_count' and isinstance(p.get('info'), dict):
            info = p['info']
            last = info.get('last_token_usage') or {}
            total = info.get('total_token_usage') or {}
            turn_tokens = last.get('total_tokens')
            if type(turn_tokens) is not int and type(last.get('input_tokens')) is int:
                turn_tokens = last['input_tokens'] + (last.get('output_tokens') if type(last.get('output_tokens')) is int else 0)
            cand = {
                'window': info.get('model_context_window'),
                'session': total.get('total_tokens'),
                'tokens': turn_tokens,
                'input': last.get('input_tokens'),
                'cached': last.get('cached_input_tokens'),
                'output': last.get('output_tokens'),
            }
            result = {k: v for k, v in cand.items() if type(v) is int and v >= 0}
            obs = _parse_iso_ts(record.get('timestamp'))
            if obs is not None:
                result['observed_at'] = obs
            result['provenance'] = 'rollout:token_count.last_token_usage'
            compacted_after = False
    return result, compacted_after


def context_sample(records):
    """Only the latest post-compaction last_token_usage estimates context."""
    sample, _ = context_state(records)
    return sample


def local_sample(cfg, sid, cwd):
    from .history import WorkspaceResolver, codex_meta, codex_record_workspaces
    if not re.fullmatch('[0-9a-fA-F-]{36}', sid):
        return {}
    c_home = Path(os.path.expandvars(
        (cfg or {}).get('history', {}).get('codex_home')
        or ((cfg or {}).get('agents') or {}).get('codex', {}).get('env', {}).get('CODEX_HOME')
        or os.getenv('CODEX_HOME', '~/.codex')
    )).expanduser()
    root = c_home / 'sessions'
    if not root.is_dir():
        return {}
    resolver = WorkspaceResolver(cwd)
    if not resolver.valid:
        return {}
    for path in root.glob('*/*/*/rollout-*-' + sid + '.jsonl'):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if not path.resolve().is_relative_to(root.resolve()):
                continue
        except OSError:
            continue
        meta = codex_meta(path)
        if meta.get('id') != sid or not resolver.belongs(meta.get('cwd', '')):
            continue
        st = path.stat()
        with path.open('rb') as f:
            offset = max(0, st.st_size - 262144)
            f.seek(offset)
            chunk = f.read(262144)
        if offset > 0:
            chunk = chunk.partition(b'\n')[2]
        tail_records = []
        foreign = False
        for line in chunk.splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if not isinstance(value, dict):
                continue
            for ws in codex_record_workspaces(value):
                if not resolver.belongs(ws):
                    foreign = True
                    break
            if foreign:
                break
            tail_records.append(value)
        if foreign:
            continue
        sample, compacted_pending = context_state(tail_records)
        if compacted_pending and not sample:
            return {'compacted_pending': True, 'observed_at': st.st_mtime, 'provenance': 'rollout:compacted'}
        if sample and 'observed_at' not in sample:
            sample['observed_at'] = st.st_mtime
        return sample
    return {}


def percent(n):
    if n is None:
        return '?'
    if 0 < n < 1:
        return '<1%'
    if 99 < n < 100:
        return '>99%'
    return f'{n:.0f}%'


def threshold_band(n: float | None) -> str:
    if n is None:
        return 'unknown'
    if n <= 0:
        return 'exhausted (0%)'
    if n < 5:
        return 'critical (<5%)'
    if n <= 15:
        return 'low (5-15%)'
    if n <= 30:
        return 'caution (15-30%)'
    return 'ok (>30%)'


def crossed(before, after, thresholds):
    if before is None or after is None:
        return None
    return min((n for n in thresholds if before > n >= after), default=None)


def _short_reset(ts: float | None, now: float) -> str:
    if not ts or ts <= 0:
        return ''
    d = dt.datetime.fromtimestamp(ts).astimezone()
    if ts - now < 20 * 3600:
        return d.strftime('%H:%M')
    return d.strftime('%d.%m %H:%M')


class Monitor:
    def __init__(self, root, cfg):
        self.base_root = Path(root)
        self.root = private_dir(self.base_root / 'usage-ui')
        self.cfg = cfg
        self.options = cfg['usage']
        self.threads: dict[str, threading.Thread] = {}
        self.stop_event = threading.Event()
        self.next = {}
        self.previous = {}
        self.sample = {}
        self.sample_key = None
        self.sample_time = 0.0

    def close(self):
        self.stop_event.set()
        for t in list(self.threads.values()):
            if t.is_alive():
                t.join(timeout=1.2)
        self.threads.clear()

    def cached(self, name):
        try:
            data = json.loads((self.root / (name + '.json')).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        cur_scope, cur_label = account_scope(name, self.cfg)
        saved_scope = data.get('account_scope')
        saved_ver = data.get('cache_version')
        if saved_ver != CACHE_VERSION or not isinstance(saved_scope, str) or not saved_scope:
            # Legacy scopeless cache (e.g. upgrade from 1.1.0-dev) cannot be trusted for current account.
            return {
                'cache_version': CACHE_VERSION,
                'account_scope': cur_scope,
                'scope_label': cur_label,
                'scope_changed': True,
                'rows': [],
                'errors': 0,
                'status': 'unknown',
                'last_attempt_status': 'legacy_invalidated',
            }
        if saved_scope != cur_scope:
            # CLI account/profile/config changed: never display stale quota from previous account.
            return {
                'cache_version': CACHE_VERSION,
                'account_scope': cur_scope,
                'scope_label': cur_label,
                'scope_changed': True,
                'rows': [],
                'errors': 0,
                'status': 'unknown',
                'last_attempt_status': 'scope_changed',
            }
        return data

    def update(self, name, force):
        if self.stop_event.is_set():
            return False
        with (self.root / (name + '.lock')).open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            item = self.cached(name)
            cur_scope, cur_label = account_scope(name, self.cfg)
            # The account may change between reading the cache and computing
            # the current scope. Never relabel old rows as a new account.
            if item and item.get('account_scope') != cur_scope:
                item = {'scope_changed': True, 'rows': [], 'errors': 0}
            now = time.time()
            attempted = item.get('last_attempt_at', item.get('attempted', 0))
            age = now - attempted
            ttl = self.options['refresh_seconds']
            errs = item.get('errors', 0)
            wait_gate = (
                5 if force else
                min(300, 15 * (2 ** min(errs - 1, 5))) if errs else
                ttl
            )
            if not item.get('scope_changed') and 0 <= age < wait_gate:
                return True
            item['cache_version'] = CACHE_VERSION
            item['attempted'] = now
            item['last_attempt_at'] = now
            item['account_scope'] = cur_scope
            item['scope_label'] = cur_label
            item.pop('scope_changed', None)
            try:
                # Never retry with a default profile after a TypeError.
                rows = probe(name, ttl, cfg=self.cfg, root=self.base_root, stop_event=self.stop_event)
                if account_scope(name, self.cfg)[0] != cur_scope:
                    raise ValueError('CLI profile changed during probe')
                stamped = []
                obs_times = []
                for r in rows:
                    d = asdict(r)
                    if d.get('scope') == 'current CLI account':
                        d['scope'] = cur_label
                    if type(d.get('observed_at')) in (int, float):
                        obs_times.append(float(d['observed_at']))
                    stamped.append(d)
                authentic_obs = min(obs_times) if obs_times else now
                item.update(
                    rows=stamped,
                    last_success_at=authentic_obs,
                    last_attempt_status='ok',
                    last_error='',
                    errors=0,
                    next_probe_at=now + ttl,
                    status='ok',
                )
            except (
                OSError, ValueError, KeyError, TypeError, AttributeError,
                subprocess.SubprocessError, NotImplementedError, TimeoutError,
            ) as exc:
                new_errs = errs + 1
                backoff = min(300, 15 * (2 ** min(new_errs - 1, 5)))
                unsupported = isinstance(exc, NotImplementedError)
                reason = (
                    'unsupported' if unsupported else
                    'timeout' if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else
                    'invalid_json' if isinstance(exc, json.JSONDecodeError) else
                    clean(str(exc) or exc.__class__.__name__)[:120]
                )
                item.update(
                    errors=new_errs,
                    last_attempt_status='unsupported' if unsupported else 'failed',
                    last_error=reason,
                    next_probe_at=now + backoff,
                    status='unsupported' if unsupported else ('degraded' if item.get('rows') else 'unknown'),
                )
            atomic_json(self.root / (name + '.json'), item)
            return True

    def refresh(self, force=False):
        if not self.options['enabled'] or self.stop_event.is_set():
            return
        for name in ('codex', 'agy'):
            if not standard(self.cfg['agents'][name], name):
                continue
            if not force and time.monotonic() < self.next.get(name, 0):
                continue
            if name in self.threads and self.threads[name].is_alive():
                continue
            self.next[name] = time.monotonic() + 15
            thread = self.threads[name] = threading.Thread(
                target=self.update, args=(name, force), daemon=True,
            )
            thread.start()

    def refresh_now(self, names=('codex', 'agy')):
        """Explicit CLI refresh; wait for local threads, preserve single-flight/backoff.
        Returns whether every requested provider has a successful observation.
        No cooldown writes or model requests.
        """
        ok = True
        for name in names:
            if not self.options['enabled'] or not standard(self.cfg['agents'][name], name):
                ok = False
                continue
            thread = self.threads.get(name)
            if thread and thread.is_alive():
                thread.join(timeout=40)
            completed = False
            if not thread or not thread.is_alive():
                completed = self.update(name, True)
            item = self.cached(name)
            now = time.time()
            current = any(r.get('observed_at', now+1)<=now<r.get('expires_at',0) for r in item.get('rows',[]))
            if not completed or item.get('last_attempt_status') != 'ok' or not current:
                ok = False
        return ok

    def rows(self):
        for name in ('codex', 'agy'):
            if not self.options['enabled'] or not standard(self.cfg['agents'][name], name):
                continue
            data = self.cached(name)
            for raw in data.get('rows', []):
                yield UsageSnapshot(**raw)

    def alerts(self):
        for row in self.rows():
            if row.status(time.time()) not in ('fresh', 'exhausted'):
                continue
            key = (row.family, row.window)
            threshold = crossed(self.previous.get(key), row.remaining_percent, self.options['warning_thresholds'])
            self.previous[key] = row.remaining_percent
            if threshold is not None:
                yield f'{row.family} {row.window} ≤ {threshold}%'

    def _window_token(self, row: UsageSnapshot | None, now: float, attempt_failed: bool, provider_unsupported: bool) -> str:
        if provider_unsupported:
            return 'N/A'
        if row is None:
            return '?'
        st = row.status(now)
        if st in ('disabled', 'unsupported'):
            return 'N/A'
        if st == 'unknown':
            return '?'
        pct = ('≈' if row.quality=='rounded' else '') + percent(row.remaining_percent)
        if st == 'stale':
            return f'~{pct}'
        if attempt_failed:
            return f'{pct} !'
        return pct

    def compact(self, width):
        if not self.options['enabled']:
            return ['Квоти вимкнено']
        now = time.time()
        by_key: dict[tuple[str, str], UsageSnapshot] = {}
        provider_state = {}
        for name in ('codex', 'agy'):
            if not standard(self.cfg['agents'][name], name):
                provider_state[name] = ('unsupported', False)
                continue
            data = self.cached(name)
            failed = data.get('last_attempt_status') == 'failed' or bool(data.get('errors'))
            unsu = data.get('last_attempt_status') == 'unsupported' or data.get('status') == 'unsupported'
            provider_state[name] = ('unsupported' if unsu else data.get('status', 'unknown'), failed)
            for raw in data.get('rows', []):
                snap = UsageSnapshot(**raw)
                by_key[(snap.family, snap.window)] = snap

        groups = [
            ('codex', 'Codex', 'Codex'),
            ('agy', 'Gemini Models', 'Gemini'),
            ('agy', 'Claude and GPT models', 'Claude/GPT' if width >= 46 else 'Claude'),
        ]
        wk_lbl = 'wk' if width < 52 else 'тиж'
        parts = []
        for prov, family, label in groups:
            p_status, failed = provider_state.get(prov, ('unknown', False))
            unsu = (p_status == 'unsupported')
            r5 = by_key.get((family, '5h'))
            rw = by_key.get((family, 'weekly'))
            v5 = self._window_token(r5, now, failed, unsu)
            vw = self._window_token(rw, now, failed, unsu)
            seg = f'{label} 5h:{v5} {wk_lbl}:{vw}'
            if width >= 72:
                resets = [r.reset_at for r in (r5, rw) if r and r.reset_at and r.reset_at > now]
                low = any(r and r.remaining_percent is not None and r.remaining_percent <= 30 for r in (r5, rw))
                if resets and (width >= 96 or low):
                    rst = _short_reset(min(resets), now)
                    if rst:
                        seg += f' ↻{rst}'
            parts.append(seg)
        joined = '  '.join(parts)
        return [joined] if len(joined) <= width - 2 else parts

    def details(self, names=('codex','agy')):
        now = time.time()
        stamp = lambda v: dt.datetime.fromtimestamp(v).astimezone().strftime('%d.%m %H:%M:%S %Z') if v else '—'
        for name in names:
            if not self.options['enabled']:
                yield f'{name} · disabled'
                continue
            if not standard(self.cfg['agents'][name], name):
                yield f'{name} · unsupported (нестандартний адаптер)'
                continue
            item = self.cached(name)
            obs_at = item.get('last_success_at')
            att_at = item.get('last_attempt_at')
            att_st = item.get('last_attempt_status', 'never')
            err_txt = item.get('last_error', '')
            nxt_at = item.get('next_probe_at')
            _, def_scope = account_scope(name, self.cfg)
            sc_lbl = item.get('scope_label') or def_scope
            busy = ' · оновлення…' if (self.threads.get(name) and self.threads[name].is_alive()) else ''
            obs_state = 'наявне' if item.get('rows') else 'відсутнє'
            err_part = f' ({err_txt})' if err_txt else ''
            yield (
                f'{name} · спостереження: {obs_state} ({stamp(obs_at)})'
                f' · остання спроба: {att_st}{err_part} ({stamp(att_at)})'
                f' · наступна: {stamp(nxt_at)} · {sc_lbl}{busy}'
            )
        for r in self.rows():
            if r.provider not in names: continue
            st = r.status(now)
            band = threshold_band(r.remaining_percent) if st in ('fresh', 'exhausted') else st
            val = 'N/A' if st in ('disabled', 'unsupported') else percent(r.remaining_percent)
            yield (
                f'{r.family} {r.window} · залишок {val} [{band}] · стан {st}'
                f' · вимір {stamp(r.observed_at)} · reset {stamp(r.reset_at)} · {r.source}'
                + (' · округлено, лише для показу' if r.quality=='rounded' else '')
            )

    def context(self, run, cwd):
        if not self.options['enabled'] or not run or not run['agent']:
            self.sample = {}
            self.sample_key = None
            return '?'
        if run['agent'] != 'codex':
            self.sample = {'provenance': 'agy:unsupported_by_cli'}
            self.sample_key = None
            return 'unknown (?)'
        if not run['session_id']:
            self.sample = {}
            self.sample_key = None
            return '?'
        key = run['session_id']
        if self.sample_key != key or time.monotonic() - self.sample_time > 5:
            self.sample_time = time.monotonic()
            self.sample_key = key
            try:
                self.sample = local_sample(self.cfg, key, cwd)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self.sample = {}
        if self.sample.get('compacted_pending'):
            return 'unknown (після compaction)'
        n, w = self.sample.get('tokens'), self.sample.get('window')
        if n is None or not w:
            return '?'
        return f'≈{n}/{w} ({percent(max(0, 100 - 100 * n / w))} вільно)'


def cells_total(parts):
    return sum(map(len, parts)) + 2 * (len(parts) - 1)


def monitor(state, cfg):
    if not hasattr(state, 'monitor'):
        state.monitor = Monitor(state.root, cfg)
    return state.monitor
