"""Opt-in offline Runtime memory profiler. Bytes, no forced GC or trimming."""
import gc
import json
import os
from pathlib import Path
import sys
import time
import tracemalloc

BASE = Path(__file__).resolve().parents[1]


def proc_memory(pid):
    result = dict(rss=None, pss=None, uss=None, swap=None)
    proc = Path('/proc') / str(pid)
    try:
        result['rss'] = int((proc/'statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError, IndexError):
        pass
    try:
        values = {}
        with (proc/'smaps_rollup').open() as stream:
            for line in stream:
                key, _, rest = line.partition(':')
                if key in ('Pss', 'Private_Clean', 'Private_Dirty', 'Private_Hugetlb', 'Swap'):
                    value, unit = rest.split()
                    if unit == 'kB':
                        values[key] = int(value) * 1024
        result['pss'] = values.get('Pss')
        result['swap'] = values.get('Swap')
        if 'Private_Clean' in values and 'Private_Dirty' in values:
            result['uss'] = sum(values.get(k, 0) for k in ('Private_Clean', 'Private_Dirty', 'Private_Hugetlb'))
    except (OSError, ValueError):
        pass
    return result


def location(filename):
    path = Path(filename)
    try:
        return path.relative_to(BASE).as_posix()
    except ValueError:
        return path.name


class Profiler:
    def __init__(self, stream, interval=15):
        self.stream = stream
        self.interval = interval
        self.start = time.monotonic()
        self.last = -float('inf')

    def __call__(self, state, *, final=False):
        now = time.monotonic()
        if not final and now - self.last < self.interval:
            return
        self.last = now
        if state.db.in_transaction:
            raise RuntimeError('Profile sample inside transaction')
        from orchestrator.provenance import BUILD
        from orchestrator.state import identity
        current, peak = tracemalloc.get_traced_memory()
        row = dict(event='profile', final=final, elapsed=round(now-self.start, 3),
                   pid=os.getpid(), identity=identity(os.getpid()), build=BUILD,
                   **proc_memory(os.getpid()), python_current=current, python_peak=peak,
                   tracer_bytes=tracemalloc.get_tracemalloc_memory(),
                   gc_count=list(gc.get_count()), gc_stats=gc.get_stats(),
                   tasks=state.one('SELECT count(*) FROM tasks')[0],
                   unfinished=state.one('SELECT count(*) FROM tasks WHERE result IS NULL')[0],
                   idle_cache_releases=getattr(getattr(state,'idle_cache',None),'releases',0),
                   idle_cache_errors=getattr(getattr(state,'idle_cache',None),'errors',0),
                   sqlite={key: state.one('PRAGMA '+key)[0] for key in
                           ('cache_size', 'page_size', 'page_count', 'freelist_count', 'mmap_size')})
        snapshot = tracemalloc.take_snapshot()
        row['top'] = [dict(file=location(s.traceback[0].filename), line=s.traceback[0].lineno,
                           bytes=s.size, count=s.count)
                      for s in snapshot.statistics('lineno')[:15]]
        del snapshot
        print(json.dumps(row), file=self.stream, flush=True)


def main():
    sys.path.insert(0, str(BASE))
    tracemalloc.start(1)
    try:
        from orchestrator.state import root_path
        root = root_path()
        if (Path.home() != root/'fixture-home' or not (root/'project'/'.git').is_dir()
                or not root.name.startswith('ai-agent-endurance-')):
            raise RuntimeError('Profiler requires an offline endurance fixture')
        from orchestrator import runtime
        cfg=runtime.load_config(root)
        if (cfg['bridge']['auto_start'] or cfg['preflight'] or any(
                cfg['agents'][agent]['command'] != [sys.executable,str(BASE/'tests/mock_agent.py'),agent]
                or cfg['agents'][agent].get('env',{}).get('MOCK_PERSISTENT') != '1'
                for agent in ('codex','agy'))):
            raise RuntimeError('Profiler refuses non-fixture agents')
        with (root/'memory-profile.partial').open('x', encoding='utf-8') as stream:
            code = runtime.main(int(sys.argv[1]), observer=Profiler(stream))
        if code in (None, 0):
            (root/'memory-profile.partial').rename(root/'memory-profile.jsonl')
        return code
    finally:
        tracemalloc.stop()


if __name__ == '__main__':
    sys.exit(main())
