"""Synthetic benchmarks for AI Orchestrator 1.1.0-beta.1.1 (Sections 12, 21 & 22).
Compares actual 1.1.0-dev code (extracted read-only from commit 9f5a71ab75609e82b2a3c5f7b3fdbc11dab89173
into a temporary directory without touching the working tree) against 1.1.0-beta.1.1 across:
  - 10 / 100 / 1000 synthetic sessions;
  - >80 MiB single JSONL rollout;
  - 6 separate catalog stages: metadata cache lookup, workspace revalidation, provisional incremental scan,
    standalone full-prefix SHA-256 integrity check, authoritative full verification, and full import;
  - Renderer throughput & latency (3000 events in compact & verbose modes).
Separates multi-run timing (median & P95, tracemalloc OFF) from dedicated Python heap memory runs
(tracemalloc ON), and never misreports cumulative process ru_maxrss as per-scenario peak.
Run with: python3 -B scripts/benchmark_beta1.py"""
import contextlib
import io
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tarfile
import tempfile
import time
import tracemalloc

SOURCE_ROOT = Path(__file__).resolve().parents[1]
BASELINE_COMMIT = '9f5a71ab75609e82b2a3c5f7b3fdbc11dab89173'
sys.path.insert(0, str(SOURCE_ROOT))

from orchestrator import history, renderer as ui
from orchestrator.console import current_project
from orchestrator.engine import load_config
from orchestrator.state import State


def _process_cumulative_rss_mib() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def _uuid(n: int) -> str:
    return f'{n:08x}-2222-4222-8222-{n:012x}'


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * q)))
    return round(sorted_vals[idx], 2)


def _time_multi(fn, runs: int = 5, setup_each=None) -> dict:
    """Measure timing over multiple untainted runs with tracemalloc disabled, then 1 memory pass."""
    wall_samples = []
    cpu_samples = []
    last_stats = history.ScanStats()
    result_count = 0
    for _ in range(runs):
        if setup_each is not None:
            setup_each()
        t0 = time.perf_counter()
        c0 = time.process_time()
        res = fn()
        wall_samples.append((time.perf_counter() - t0) * 1000.0)
        cpu_samples.append((time.process_time() - c0) * 1000.0)
        last_stats = history.LAST_SCAN_STATS
        result_count = len(res) if isinstance(res, list) else (res if isinstance(res, int) else 1)

    if setup_each is not None:
        setup_each()
    tracemalloc.start()
    tracemalloc.reset_peak()
    try:
        _ = fn()
        _, py_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    wall_samples.sort()
    cpu_samples.sort()
    return {
        'runs': runs,
        'result_count': result_count,
        'median_wall_ms': _percentile(wall_samples, 0.50),
        'p95_wall_ms': _percentile(wall_samples, 0.95),
        'median_cpu_ms': _percentile(cpu_samples, 0.50),
        'py_heap_peak_kib': round(py_peak / 1024.0, 1),
        'bytes_read': last_stats.bytes_read,
        'git_subprocesses': last_stats.git_subprocesses,
        'sqlite_writes': last_stats.sqlite_writes,
        'cache_hits': last_stats.cache_hits,
        'incremental_hits': last_stats.incremental_hits,
        'full_scans': last_stats.full_scans,
        'prefix_sha_checks': last_stats.prefix_sha_checks,
        'workspace_rechecks': last_stats.workspace_rechecks,
    }


def _extract_actual_110dev_tree(dest_dir: Path) -> bool:
    """Extract actual 1.1.0-dev orchestrator package from Git commit 9f5a71ab... without switching branch."""
    proc = subprocess.run(
        ['git', '-C', str(SOURCE_ROOT), 'archive', '--format=tar', BASELINE_COMMIT, 'orchestrator', 'config.example.json'],
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        return False
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode='r:') as tf:
        tf.extractall(path=dest_dir, filter='data')
    return (dest_dir / 'orchestrator/history.py').is_file()


def _run_actual_110dev_subprocess(baseline_dir: Path, repo: Path, codex_home: Path, agy_home: Path, runs: int) -> dict:
    """Execute the real 1.1.0-dev history.discover() in an isolated child interpreter."""
    driver = (
        "import json, resource, sys, time, tracemalloc\n"
        f"sys.path.insert(0, {str(baseline_dir)!r})\n"
        "from orchestrator import history\n"
        f"cfg = {{'history': {{'codex_home': {str(codex_home)!r}, 'agy_home': {str(agy_home)!r}}}}}\n"
        f"repo = {str(repo)!r}\n"
        "walls, cpus, matched = [], [], 0\n"
        f"for _ in range({runs}):\n"
        "    t0 = time.perf_counter(); c0 = time.process_time()\n"
        "    items = history.discover(repo, cfg)\n"
        "    walls.append((time.perf_counter() - t0) * 1000.0)\n"
        "    cpus.append((time.process_time() - c0) * 1000.0)\n"
        "    matched = len(items)\n"
        "tracemalloc.start(); tracemalloc.reset_peak()\n"
        "_ = history.discover(repo, cfg)\n"
        "_, peak = tracemalloc.get_traced_memory(); tracemalloc.stop()\n"
        "walls.sort(); cpus.sort()\n"
        "p50 = round(walls[len(walls)//2], 2)\n"
        "p95 = round(walls[min(len(walls)-1, int(len(walls)*0.95))], 2)\n"
        "rss = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)\n"
        "print(json.dumps({'source': 'actual_1.1.0-dev_commit_' + '9f5a71ab7560', 'runs': len(walls), "
        "'matched': matched, 'median_wall_ms': p50, 'p95_wall_ms': p95, "
        "'median_cpu_ms': round(cpus[len(cpus)//2], 2), 'py_heap_peak_kib': round(peak / 1024.0, 1), "
        "'child_process_rss_mib': rss}))\n"
    )
    p = subprocess.run(
        [sys.executable, '-B', '-c', driver],
        capture_output=True, text=True, timeout=60,
    )
    if p.returncode != 0:
        return {'source': 'error', 'stderr': p.stderr[-400:]}
    return json.loads(p.stdout.strip())


def run_catalog_benchmarks():
    rows_out = []
    with tempfile.TemporaryDirectory() as base_extract:
        baseline_dir = Path(base_extract)
        has_real_baseline = _extract_actual_110dev_tree(baseline_dir)

        for count in (10, 100, 1000):
            runs = 5 if count <= 100 else 3
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                repo = base / 'project_a'
                other = base / 'project_b'
                for d in (repo, other):
                    d.mkdir()
                    subprocess.run(['git', 'init', '-q', str(d)], check=True)
                rt = base / 'runtime'
                rt.mkdir()
                state = State(rt)
                proj = current_project(state, repo)
                c_home = base / 'codex'
                a_home = base / 'agy'
                cfg = load_config(rt)
                cfg['history'] = {'codex_home': str(c_home), 'agy_home': str(a_home)}
                sdir = c_home / 'sessions/2026/12/15'
                sdir.mkdir(parents=True)
                for i in range(1, count + 1):
                    sid = _uuid(i)
                    target = repo if i % 2 == 0 else other
                    payload = (
                        json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(target)}}) + '\n'
                        + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': f'Synthetic task {i}'}}) + '\n'
                        + json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                                      'content': [{'type': 'output_text', 'text': 'Synthetic progress ' * 25}]}}) + '\n'
                    )
                    (sdir / f'rollout-2026-12-15-{sid}.jsonl').write_text(payload, encoding='utf-8')

                actual_dev = (
                    _run_actual_110dev_subprocess(baseline_dir, repo, c_home, a_home, runs)
                    if has_real_baseline
                    else {'source': 'unavailable_outside_git'}
                )

                cold = _time_multi(
                    lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                    runs=runs,
                    setup_each=lambda: state.write('DELETE FROM session_catalog'),
                )
                # Populate catalog once before warm metadata cache lookup + workspace revalidation runs:
                history.discover(str(repo), cfg, state=state, project_id=proj['id'])
                warm = _time_multi(
                    lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                    runs=runs,
                )
                db_bytes = (rt / 'state-v6/runtime.db').stat().st_size + (
                    (rt / 'state-v6/runtime.db-wal').stat().st_size if (rt / 'state-v6/runtime.db-wal').exists() else 0
                )
                rows_out.append({
                    'scenario': f'{count} sessions',
                    'actual_110dev': actual_dev,
                    'beta11_cold_full_scan': cold,
                    'beta11_warm_metadata_and_workspace_recheck': warm,
                    'sqlite_bytes': db_bytes,
                })
                state.close()

        # Large >80 MiB single JSONL benchmark across all 6 distinct stages + actual 1.1.0-dev baseline.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / 'project_large'
            sub = repo / 'subdir'
            sub.mkdir(parents=True)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            rt = base / 'runtime'
            rt.mkdir()
            state = State(rt)
            proj = current_project(state, repo)
            c_home = base / 'codex'
            a_home = base / 'agy'
            cfg = load_config(rt)
            cfg['history'] = {'codex_home': str(c_home), 'agy_home': str(a_home)}
            sid = _uuid(9001)
            big_file = c_home / f'sessions/2026/12/15/rollout-2026-12-15-{sid}.jsonl'
            big_file.parent.mkdir(parents=True)
            line_block = (json.dumps({
                'type': 'response_item',
                'payload': {'type': 'message', 'role': 'assistant',
                            'content': [{'type': 'output_text', 'text': 'S' * 32768}]},
            }) + '\n').encode('utf-8')
            with big_file.open('wb') as f:
                f.write((json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(sub)}}) + '\n').encode())
                f.write((json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Initial >80MiB benchmark topic'}}) + '\n').encode())
                for _ in range(2650):
                    f.write(line_block)
            base_size = big_file.stat().st_size
            file_mib = round(base_size / (1024 * 1024), 2)

            actual_dev_large = (
                _run_actual_110dev_subprocess(baseline_dir, repo, c_home, a_home, 3)
                if has_real_baseline
                else {'source': 'unavailable_outside_git'}
            )

            # Stage 5a: Cold authoritative full scan
            stage_cold_full = _time_multi(
                lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                runs=3,
                setup_each=lambda: state.write('DELETE FROM session_catalog'),
            )
            history.discover(str(repo), cfg, state=state, project_id=proj['id'])

            # Stage 1: Metadata cache lookup + live workspace recheck (warm)
            stage_metadata_cache = _time_multi(
                lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                runs=5,
            )

            # Stage 2: Workspace revalidation after Git topology change (nested .git created & removed without re-reading 83 MiB)
            def _toggle_nested_git():
                dg = sub / '.git'
                if dg.exists():
                    subprocess.run(['rm', '-rf', str(dg)], check=True)
                subprocess.run(['git', 'init', '-q', str(sub)], check=True)

            stage_workspace_revalidation = _time_multi(
                lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                runs=5,
                setup_each=_toggle_nested_git,
            )
            if (sub / '.git').exists():
                import shutil as _sh
                _sh.rmtree(sub / '.git')
            history.discover(str(repo), cfg, state=state, project_id=proj['id'])

            # Stage 4: Standalone full-prefix SHA-256 integrity check over the entire >80 MiB verified prefix
            def _prefix_sha_only():
                st = history.ScanStats()
                history.LAST_SCAN_STATS = st
                fd = os.open(big_file, os.O_RDONLY)
                try:
                    _, n = history._hash_fd_range(fd, 0, base_size, st)
                    return n
                finally:
                    os.close(fd)

            stage_prefix_sha256 = _time_multi(_prefix_sha_only, runs=5)

            # Stage 3: Provisional incremental append scan (verifies full prefix SHA-256 + parses 10 newly appended records)
            append_payload = b''.join(
                (json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': f'Appended turn {j}'}}) + '\n').encode()
                for j in range(10)
            )

            def _reset_and_append():
                with big_file.open('r+b') as f:
                    f.truncate(base_size)
                history.discover(str(repo), cfg, state=state, project_id=proj['id'])
                with big_file.open('ab') as f:
                    f.write(append_payload)

            stage_incremental_append = _time_multi(
                lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                runs=3,
                setup_each=_reset_and_append,
            )

            # Stage 5b: Authoritative verify_native_resume (FD open + full prefix SHA-256 + workspace check)
            stage_authoritative_resume = _time_multi(
                lambda: 1 if history.verify_native_resume(state, proj['id'], str(repo), cfg, 'codex', sid)[0] else 0,
                runs=3,
            )

            # Stage 6: Full import (single-FD full streaming read_session + message extraction + atomic SQLite write)
            item_for_import = history.discover(str(repo), cfg, state=state, project_id=proj['id'])[0]
            stage_full_import = _time_multi(
                lambda: 1 if history.import_session(state, proj, item_for_import, cfg) else 0,
                runs=3,
            )

            # File replacement & deletion checks
            rep = big_file.with_suffix('.new')
            rep.write_text(
                json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(repo)}}) + '\n'
                + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Replaced file'}}) + '\n',
                encoding='utf-8',
            )
            os.replace(rep, big_file)
            stage_replace = _time_multi(
                lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                runs=1,
            )
            big_file.unlink()
            stage_delete = _time_multi(
                lambda: history.discover(str(repo), cfg, state=state, project_id=proj['id']),
                runs=1,
            )
            state.close()

    return rows_out, {
        'file_mib': file_mib,
        'actual_110dev': actual_dev_large,
        '1_metadata_cache_lookup': stage_metadata_cache,
        '2_workspace_revalidation_git_change': stage_workspace_revalidation,
        '3_provisional_incremental_append_10': stage_incremental_append,
        '4_prefix_sha256_integrity_only': stage_prefix_sha256,
        '5a_cold_full_streaming_scan': stage_cold_full,
        '5b_authoritative_verify_native_resume': stage_authoritative_resume,
        '6_full_import_session': stage_full_import,
        'file_replacement': stage_replace,
        'file_deletion': stage_delete,
    }


def run_renderer_benchmarks():
    class BenchTTY(io.StringIO):
        def isatty(self):
            return True

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        repo = base / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        rt = base / 'runtime'
        rt.mkdir()
        state = State(rt)
        proj = current_project(state, repo)
        cfg = load_config(rt)
        cfg['usage']['enabled'] = False
        tid = state.create(proj['id'], 'renderer benchmark')
        results = {}
        for mode_name in ('compact', 'verbose'):
            cfg['ui']['mode'] = mode_name
            out = BenchTTY()
            latencies_us = []
            with contextlib.redirect_stdout(out):
                old_term = os.environ.get('TERM')
                os.environ['TERM'] = 'xterm'
                os.environ.pop('NO_COLOR', None)
                try:
                    t0 = time.perf_counter()
                    with ui.Renderer(state, tid, False, cfg) as display:
                        for i in range(1000):
                            e1 = ui.UIEvent('tool_started', 'read_file · інструмент', 'codex', 1,
                                            tool_id=f't{i}', tool_name='read_file', operation_type='read')
                            e2 = ui.UIEvent('tool_completed', 'read_file · інструмент · виконано', 'codex', 1,
                                            tool_id=f't{i}', tool_name='read_file', operation_type='read', result='ok')
                            s = time.perf_counter()
                            display.render(e1)
                            display.render(e2)
                            latencies_us.append((time.perf_counter() - s) * 5e5)
                        for j in range(1000):
                            ev = ui.UIEvent('assistant_delta', 'фрагмент тексту ' + ('\n' if j % 20 == 19 else ''),
                                            'codex', 1, 'gpt-6', key='m1')
                            s = time.perf_counter()
                            display.render(ev)
                            latencies_us.append((time.perf_counter() - s) * 1e6)
                    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                finally:
                    if old_term is None:
                        os.environ.pop('TERM', None)
                    else:
                        os.environ['TERM'] = old_term
            lines_emitted = len(out.getvalue().splitlines())
            latencies_us.sort()
            results[mode_name] = {
                'events_processed': 3000,
                'total_wall_ms': total_ms,
                'lines_emitted': lines_emitted,
                'median_event_latency_us': _percentile(latencies_us, 0.50),
                'p95_event_latency_us': _percentile(latencies_us, 0.95),
            }
        state.close()
    return results


if __name__ == '__main__':
    cat_rows, large_stats = run_catalog_benchmarks()
    rend_stats = run_renderer_benchmarks()
    report = {
        'baseline_commit': BASELINE_COMMIT,
        'process_cumulative_ru_maxrss_mib': _process_cumulative_rss_mib(),
        'session_catalog_scaling': cat_rows,
        'large_rollout_stages': large_stats,
        'renderer': rend_stats,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
