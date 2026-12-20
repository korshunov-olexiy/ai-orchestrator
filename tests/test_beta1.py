"""Comprehensive regression suite for AI Orchestrator 1.1.0-beta.1:
Stage A (Session Integrity), Stage B (Native Session Catalog),
Stage C (Terminal Refinement), and Stage D (Usage Monitor 2.0)."""
import contextlib
import errno
import faulthandler
import fcntl
import io
import json
import os
from pathlib import Path
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest.mock import patch

from orchestrator import history, memory, renderer as ui, routing, runtime, usage
from orchestrator.console import attach_native, current_project, search_memory, show_native, show_native_detail
from orchestrator.engine import context_prompt, load_config, run_task, stream_updates
from orchestrator.events import Stream, normalize
from orchestrator.state import State

SOURCE = Path(__file__).resolve().parents[1]
MOCK = SOURCE / 'tests/mock_agent.py'


class TTYBuffer(io.StringIO):
    def isatty(self):
        return True


def setUpModule():
    faulthandler.dump_traceback_later(180, exit=True)


def tearDownModule():
    faulthandler.cancel_dump_traceback_later()


def _drain_pty(master: int, timeout: float = 0.08, max_total: float = 1.5) -> bytes:
    """Non-blocking bounded PTY drain handling EIO/EOF and optional unchanged-panel silence."""
    os.set_blocking(master, False)
    chunks = []
    start = time.monotonic()
    deadline = start + max_total
    idle_wait = timeout
    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        wait = min(idle_wait, max(0.0, deadline - now))
        ready, _, _ = select.select([master], [], [], wait)
        if not ready:
            break
        try:
            data = os.read(master, 16384)
        except BlockingIOError:
            break
        except OSError as exc:
            if exc.errno == errno.EIO:
                break
            raise
        if not data:
            break
        chunks.append(data)
        idle_wait = 0.015
    return b''.join(chunks)


def _uuid(n: int) -> str:
    return f'{n:08x}-1111-4111-8111-{n:012x}'


class SessionIntegrityRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / 'repo_a'
        self.other = self.base / 'repo_b'
        for d in (self.repo, self.other):
            d.mkdir()
            subprocess.run(['git', 'init', '-q', str(d)], check=True)
        self.rt = self.base / 'runtime'
        self.rt.mkdir()
        self.state = State(self.rt)
        self.proj = current_project(self.state, self.repo)
        self.other_proj = current_project(self.state, self.other)
        self.cfg = load_config(self.rt)
        self.c_home = self.base / 'codex'
        self.a_home = self.base / 'agy'
        self.cfg['history'] = {'codex_home': str(self.c_home), 'agy_home': str(self.a_home)}

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def write_jsonl(self, path: Path, rows: list):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows), encoding='utf-8')

    def test_01_middle_foreign_codex_and_02_late_foreign_agy_excluded(self):
        # 1. Foreign turn_context.cwd buried in the middle of a >512 KiB Codex rollout.
        sid_mid = _uuid(1)
        pad = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
               'content': [{'type': 'output_text', 'text': 'x' * 8192}]}}
        rows = [{'type': 'session_meta', 'payload': {'id': sid_mid, 'cwd': str(self.repo)}},
                {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Початок у repo_a'}}]
        rows.extend([pad] * 25)  # >200 KiB before middle
        rows.append({'type': 'turn_context', 'payload': {'cwd': str(self.other)}})
        rows.extend([pad] * 25)  # >200 KiB after middle (beyond 128 KiB tail)
        rows.append({'type': 'turn_context', 'payload': {'cwd': str(self.repo)}})
        p_codex = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_mid}.jsonl'
        self.write_jsonl(p_codex, rows)

        # 2. Foreign cwd at the end of a long (>120 lines) agy transcript.
        sid_agy = _uuid(2)
        p_agy = self.a_home / 'brain' / sid_agy / '.system_generated/logs/transcript_full.jsonl'
        agy_rows = [{'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                     'cwd': str(self.repo), 'content': '<USER_REQUEST>Початковий запит</USER_REQUEST>'}]
        for i in range(110):
            agy_rows.append({'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': f'step {i}'})
        agy_rows.append({'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
                         'cwd': str(self.other), 'content': '<USER_REQUEST>Пізній чужий запит</USER_REQUEST>'})
        self.write_jsonl(p_agy, agy_rows)
        self.write_jsonl(self.a_home / 'history.jsonl', [{'conversationId': sid_agy, 'workspace': str(self.repo)}])

        listed = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(listed, [])

        diag = {x.sid: x for x in history.discover(
            str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'], statuses='all'
        )}
        self.assertEqual(diag[sid_mid].validation_status, 'mixed_workspace')
        self.assertEqual(diag[sid_agy].validation_status, 'mixed_workspace')
        with self.assertRaises(ValueError):
            history.read_session(diag[sid_mid], str(self.repo), self.cfg)
        with self.assertRaises(ValueError):
            history.read_session(diag[sid_agy], str(self.repo), self.cfg)

    def test_03_04_05_toctou_file_and_uuid_replacement_and_missing_meta(self):
        sid = _uuid(3)
        other_sid = _uuid(4)
        p = self.c_home / 'sessions/2026/12/rollout-toctou.jsonl'
        self.write_jsonl(p, [
            {'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'оригінал'}},
        ])
        found = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(len(found), 1)
        stale_item = found[0]

        # 3 & 5: Replace file content after discover() with JSONL lacking session_meta.
        self.write_jsonl(p, [
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'replacement with no workspace'}},
        ])
        with self.assertRaises(ValueError):
            history.read_session(stale_item)
        with self.assertRaises(ValueError):
            attach_native(self.state, self.proj, stale_item, prompt='resume', cfg=self.cfg)
        self.assertEqual(self.state.one('SELECT count(*) FROM tasks')[0], 0)
        self.assertEqual(history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id']), [])

        # 4: Replace UUID after discover().
        self.write_jsonl(p, [
            {'type': 'session_meta', 'payload': {'id': other_sid, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'інший UUID'}},
        ])
        with self.assertRaises(ValueError):
            history.read_session(stale_item, str(self.repo), self.cfg)
        with self.assertRaises(ValueError):
            attach_native(self.state, self.proj, stale_item, prompt='resume', cfg=self.cfg)
        self.assertEqual(self.state.one('SELECT count(*) FROM tasks')[0], 0)

    def test_06_07_08_09_malformed_partial_maxline_and_midread_mutation(self):
        # 6. Malformed historical workspace record -> corrupted.
        sid_bad = _uuid(6)
        p_bad = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_bad}.jsonl'
        p_bad.parent.mkdir(parents=True, exist_ok=True)
        p_bad.write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': sid_bad, 'cwd': str(self.repo)}}) + '\n'
            + '{"type":"turn_context","payload":{"cwd":"' + str(self.other) + '" BROKEN\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'після пошкодження'}}) + '\n',
            encoding='utf-8',
        )
        self.assertEqual(history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id']), [])
        bad_item = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'], statuses=('corrupted',))[0]
        self.assertEqual(bad_item.validation_status, 'corrupted')
        with self.assertRaises(ValueError):
            history.import_session(self.state, self.proj, bad_item, self.cfg)
        p_bad.unlink()

        # 7. Allowable unfinished trailing JSONL line (no '\n') vs unfinished initial line.
        sid_init = _uuid(70)
        p_init = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_init}.jsonl'
        p_init.write_text('{"type":"session_meta","payload":{"id":"' + sid_init, encoding='utf-8')
        inc = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'], statuses=('incomplete',))
        self.assertEqual([x.sid for x in inc], [sid_init])
        p_init.unlink()

        sid_part = _uuid(71)
        p_part = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_part}.jsonl'
        line1 = json.dumps({'type': 'session_meta', 'payload': {'id': sid_part, 'cwd': str(self.repo)}}) + '\n'
        line2 = json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Перший запит'}}) + '\n'
        partial = '{"type":"event_msg","payload":{"type":"user_message","message":"Другий запит"}}'
        p_part.write_text(line1 + line2 + partial, encoding='utf-8')
        ver = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual([x.sid for x in ver], [sid_part])
        self.assertEqual(ver[0].warnings, 1)
        row = self.state.one('SELECT verified_offset FROM session_catalog WHERE session_id=?', (sid_part,))
        self.assertEqual(row['verified_offset'], len((line1 + line2).encode('utf-8')))
        # Now finish the partial line with '\n' -> incremental scan picks up 'Другий запит' and clears partial warning.
        with p_part.open('ab') as f:
            f.write(b'\n')
        ver2 = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(ver2[0].last_preview, 'Другий запит')
        self.assertEqual(ver2[0].warnings, 0)
        p_part.unlink()

        # 8. Oversized line > MAX_LINE -> corrupted.
        sid_big = _uuid(8)
        p_big = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_big}.jsonl'
        with p_big.open('wb') as f:
            f.write((json.dumps({'type': 'session_meta', 'payload': {'id': sid_big, 'cwd': str(self.repo)}}) + '\n').encode())
            f.write(b'{"type":"pad","v":"' + (b'a' * (history.MAX_LINE + 32)) + b'"}\n')
        self.assertEqual(history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id']), [])
        c_items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'], statuses=('corrupted',))
        self.assertEqual([x.sid for x in c_items], [sid_big])
        p_big.unlink()

        # 9. Concurrent replacement during reading -> detected via fstat/lstat TOCTOU check.
        sid_race = _uuid(9)
        p_race = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_race}.jsonl'
        self.write_jsonl(p_race, [
            {'type': 'session_meta', 'payload': {'id': sid_race, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'race'}},
        ])
        orig_stream = history._stream_fd_lines

        def mutating_stream(fd, start_offset, limit, stats, *args, **kwargs):
            yield from orig_stream(fd, start_offset, limit, stats, *args, **kwargs)
            tmp_new = p_race.with_suffix('.replacement')
            tmp_new.write_text('{"corrupt\n', encoding='utf-8')
            os.replace(tmp_new, p_race)

        with patch.object(history, '_stream_fd_lines', side_effect=mutating_stream):
            res = history.validate_session_file('codex', p_race, str(self.repo), self.cfg, allowed_root=self.c_home)
        self.assertIn(res.validation_status, ('incomplete', 'corrupted'))

        # 9b. In-place middle modification during reading (same size, updated mtime/ctime) -> rejected by TOCTOU check.
        sid_mid_race = _uuid(90)
        p_mid_race = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_mid_race}.jsonl'
        repo_a_str = str(self.repo)
        other_padded = str(self.other)
        if len(other_padded) < len(repo_a_str):
            alt_other = self.base / ('repo_b_' + 'x' * (len(repo_a_str) - len(other_padded)))
        else:
            alt_other = self.other
        alt_other.mkdir(exist_ok=True)
        subprocess.run(['git', 'init', '-q', str(alt_other)], check=True)
        repo_same_len = self.base / ('repo_a_' + 'y' * max(1, len(str(alt_other)) - len(str(self.base / 'repo_a_'))))
        repo_same_len.mkdir(exist_ok=True)
        subprocess.run(['git', 'init', '-q', str(repo_same_len)], check=True)
        # Ensure exact same string length for in-place byte replacement test:
        if len(str(repo_same_len)) == len(str(alt_other)):
            self.write_jsonl(p_mid_race, [
                {'type': 'session_meta', 'payload': {'id': sid_mid_race, 'cwd': str(repo_same_len)}},
                {'type': 'turn_context', 'payload': {'cwd': str(repo_same_len)}},
                {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'in-place race'}},
            ])

            def inplace_mutating_stream(fd, start_offset, limit, stats, *args, **kwargs):
                yield from orig_stream(fd, start_offset, limit, stats, *args, **kwargs)
                raw_b = p_mid_race.read_bytes().replace(str(repo_same_len).encode(), str(alt_other).encode(), 1)
                with p_mid_race.open('r+b') as wf:
                    wf.seek(0)
                    wf.write(raw_b)
                    wf.flush()
                st_cur = p_mid_race.stat()
                os.utime(p_mid_race, ns=(st_cur.st_atime_ns, st_cur.st_mtime_ns + 1_000_000))

            # Stop on first attempt by raising retry count check: verify mutated_same_size forces rescan and catches conflict!
            calls = []

            def once_inplace(fd, start_offset, limit, stats, *args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    yield from inplace_mutating_stream(fd, start_offset, limit, stats, *args, **kwargs)
                else:
                    yield from orig_stream(fd, start_offset, limit, stats, *args, **kwargs)

            with patch.object(history, '_stream_fd_lines', side_effect=once_inplace):
                res_ip = history.validate_session_file('codex', p_mid_race, str(repo_same_len), self.cfg, allowed_root=self.c_home)
            self.assertGreaterEqual(len(calls), 2)
            self.assertIn(res_ip.validation_status, ('foreign_workspace', 'mixed_workspace', 'incomplete'))
            p_mid_race.unlink()

    def test_10_11_12_worktree_identity_nested_submodule_clone_and_aliases(self):
        subdir = self.repo / 'src/pkg'
        subdir.mkdir(parents=True)
        self.assertTrue(history.belongs(str(subdir), str(self.repo)))

        # Nested independent Git repo inside self.repo -> excluded.
        nested = self.repo / 'vendor/independent'
        nested.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(nested)], check=True)
        self.assertFalse(history.belongs(str(nested), str(self.repo)))

        # Git submodule style .git file inside self.repo -> excluded.
        submod = self.repo / 'modules/sub'
        submod.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(self.base / 'bare_sub')], check=True)
        (submod / '.git').write_text(f'gitdir: {self.base / "bare_sub" / ".git"}\n', encoding='utf-8')
        self.assertFalse(history.belongs(str(submod), str(self.repo)))

        # Linked Git worktree -> distinct from main worktree.
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=T', '-c', 'user.email=t@e.invalid',
                        'commit', '--allow-empty', '-qm', 'init'], check=True)
        wt = self.base / 'linked_wt'
        subprocess.run(['git', '-C', str(self.repo), 'worktree', 'add', '-q', '-b', 'wt-branch', str(wt)], check=True)
        self.assertFalse(history.belongs(str(wt), str(self.repo)))
        self.assertTrue(history.belongs(str(wt), str(wt)))

        # Separate clone with identical remote URL -> distinct worktree (purely local remote URL, zero network).
        local_remote = str(self.base / 'shared_origin.git')
        subprocess.run(['git', 'init', '--bare', '-q', local_remote], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'remote', 'add', 'origin', local_remote], check=True)
        clone = self.base / 'separate_clone'
        subprocess.run(['git', 'clone', '-q', str(self.repo), str(clone)], check=True)
        subprocess.run(['git', '-C', str(clone), 'remote', 'set-url', 'origin', local_remote], check=True)
        self.assertFalse(history.belongs(str(clone), str(self.repo)))

        # Symlink alias (Android /sdcard -> /storage/emulated/0 style) & symlink escape.
        alias_root = self.base / 'sdcard_alias'
        alias_root.symlink_to(self.repo, target_is_directory=True)
        self.assertTrue(history.belongs(str(alias_root), str(self.repo)))
        self.assertTrue(history.belongs(str(alias_root / 'src/pkg'), str(self.repo)))
        escape = self.repo / 'escape_to_other'
        escape.symlink_to(self.other, target_is_directory=True)
        self.assertFalse(history.belongs(str(escape), str(self.repo)))

        # Deleted directory -> False.
        gone = self.base / 'deleted_dir'
        gone.mkdir()
        gone.rmdir()
        self.assertFalse(history.belongs(str(gone), str(self.repo)))

    def test_13_14_17_atomic_attach_dedup_and_concurrent_race(self):
        sid = _uuid(14)
        p = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid}.jsonl'
        self.write_jsonl(p, [
            {'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Конкурентний імпорт'}},
        ])
        item = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])[0]

        # Two separate State connections racing to attach the exact same session simultaneously.
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker(prompt_text):
            st = State(self.rt)
            try:
                proj = current_project(st, self.repo)
                local_item = history.NativeSession('codex', sid, p, str(self.repo), item.modified, [])
                barrier.wait(timeout=5)
                tid = attach_native(st, proj, local_item, prompt=prompt_text, cfg=self.cfg)
                results.append(tid)
            except Exception as exc:
                errors.append(exc)
            finally:
                st.close()

        threads = [threading.Thread(target=worker, args=('Одне й те саме доручення',)) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        # Idempotent pending task reuse prevents duplicate tasks and duplicate conversations!
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.state.one('SELECT count(*) FROM conversations')[0], 1)
        self.assertEqual(self.state.one('SELECT count(*) FROM tasks')[0], 1)

    def test_15_16_18_post_bind_workspace_drift_blocks_native_resume_and_failover_leak(self):
        sid = _uuid(16)
        p = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid}.jsonl'
        self.write_jsonl(p, [
            {'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Секретний контекст чужого проєкту'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
             'content': [{'type': 'output_text', 'text': 'FOREIGN_MARKER_9911'}]}},
        ])
        for a in ('codex', 'agy'):
            self.cfg['agents'][a]['command'] = [sys.executable, str(MOCK), a]
        self.cfg['bridge']['auto_start'] = False
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=T', '-c', 'user.email=t@e.invalid',
                        'commit', '--allow-empty', '-qm', 'init'], check=True)

        item = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])[0]
        tid = attach_native(self.state, self.proj, item, prompt='Продовж роботу', cfg=self.cfg)
        self.assertIn('FOREIGN_MARKER_9911', context_prompt(self.state, self.state.task(tid), {}, 'agy', 12000))

        # Now simulate the user continuing that session directly via Codex CLI in another directory!
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'turn_context', 'payload': {'cwd': str(self.other)}}) + '\n')
        before_bytes = p.read_bytes()

        rc = run_task(self.state, tid, self.cfg, order=['codex', 'agy'], full=True, auto_wait=False, wait_seconds=0)
        self.assertEqual(rc, 2)
        self.assertEqual(self.state.task(tid)['status'], 'needs_review')
        self.assertEqual(self.state.task(tid)['reason'], 'mixed_workspace')
        # Native provider file was NOT deleted or altered, no CLI run was launched, and tainted history was isolated!
        self.assertEqual(p.read_bytes(), before_bytes)
        self.assertEqual(self.state.one('SELECT count(*) FROM runs WHERE task_id=?', (tid,))[0], 0)
        self.assertNotIn('FOREIGN_MARKER_9911', context_prompt(self.state, self.state.task(tid), {}, 'agy', 12000))

        # Continuing with fresh=True safely starts a brand-new session with verified task context only!
        rc_fresh = run_task(self.state, tid, self.cfg, order=['codex'], full=True, auto_wait=False, wait_seconds=0, fresh=True)
        self.assertEqual(rc_fresh, 0)
        self.assertEqual(self.state.task(tid)['status'], 'done')

    def test_truncated_empty_unknown_and_unproven_unavailable_blocked_before_resume(self):
        # 1. Indexed verified session later truncated to 0 bytes -> incomplete ('empty_file') -> resume BLOCKED!
        sid_trunc = _uuid(301)
        p_trunc = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_trunc}.jsonl'
        self.write_jsonl(p_trunc, [
            {'type': 'session_meta', 'payload': {'id': sid_trunc, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Нормальна сесія до обнулення'}},
        ])
        item = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])[0]
        tid = attach_native(self.state, self.proj, item, prompt='Продовж після обнулення', cfg=self.cfg)
        p_trunc.write_bytes(b'')
        ok_t, st_t, rsn_t, _ = history.verify_native_resume(
            self.state, self.proj['id'], str(self.repo), self.cfg, 'codex', sid_trunc
        )
        self.assertFalse(ok_t)
        self.assertEqual(st_t, 'incomplete')
        self.assertEqual(rsn_t, 'empty_file')
        self.assertTrue(p_trunc.exists())

        # 2. agy transcript with no workspace anywhere -> 'unknown' -> automatic native resume BLOCKED!
        sid_unk = _uuid(302)
        p_unk = self.a_home / 'brain' / sid_unk / '.system_generated/logs/transcript_full.jsonl'
        self.write_jsonl(p_unk, [
            {'type': 'USER_INPUT', 'source': 'USER_EXPLICIT', 'status': 'DONE',
             'content': '<USER_REQUEST>Невідомий каталог</USER_REQUEST>'},
        ])
        ok_u, st_u, _, _ = history.verify_native_resume(
            self.state, self.proj['id'], str(self.repo), self.cfg, 'agy', sid_unk
        )
        self.assertFalse(ok_u)
        self.assertEqual(st_u, 'unknown')

        # 3. Missing local file WITHOUT independent SQLite ownership proof -> 'unavailable' BLOCKED!
        sid_ghost = _uuid(303)
        ok_g, st_g, rsn_g, _ = history.verify_native_resume(
            self.state, self.proj['id'], str(self.repo), self.cfg, 'codex', sid_ghost
        )
        self.assertFalse(ok_g)
        self.assertEqual(st_g, 'unavailable')
        self.assertEqual(rsn_g, 'no_ownership_proof')

        # 4. Missing local file WITH verified SQLite catalog/import provenance (post-compaction cleanup) -> ALLOWED!
        sid_comp = _uuid(304)
        p_comp = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_comp}.jsonl'
        self.write_jsonl(p_comp, [
            {'type': 'session_meta', 'payload': {'id': sid_comp, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'До стискання провайдером'}},
        ])
        comp_item = [x for x in history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
                     if x.sid == sid_comp][0]
        _ = attach_native(self.state, self.proj, comp_item, prompt='Відновлення після compaction', cfg=self.cfg)
        p_comp.unlink()
        ok_c, st_c, _, _ = history.verify_native_resume(
            self.state, self.proj['id'], str(self.repo), self.cfg, 'codex', sid_comp
        )
        self.assertTrue(ok_c)
        self.assertEqual(st_c, 'unavailable')

    def test_codex_cooldown_immediate_agy_quarantines_drifted_history_and_fts5(self):
        # Section 12 & 13: Codex imported, then drifted to foreign workspace while Codex is on cooldown -> agy runs first.
        sid = _uuid(305)
        p = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid}.jsonl'
        self.write_jsonl(p, [
            {'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Історичний запит DRIFTTOKEN7788'}},
            {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
             'content': [{'type': 'output_text', 'text': 'Історична відповідь DRIFTTOKEN7788'}]}},
        ])
        for a in ('codex', 'agy'):
            self.cfg['agents'][a]['command'] = [sys.executable, str(MOCK), a]
        self.cfg['bridge']['auto_start'] = False
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.name=T', '-c', 'user.email=t@e.invalid',
                        'commit', '--allow-empty', '-qm', 'init'], check=True)

        item = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])[0]
        tid = attach_native(self.state, self.proj, item, prompt='Користувацька вимога USERREQ5544 DRIFTTOKEN7788', cfg=self.cfg)
        # Before workspace drift, both context_prompt and FTS5 recall find imported history.
        self.assertIn('Історична відповідь DRIFTTOKEN7788',
                      context_prompt(self.state, self.state.task(tid), {}, 'agy', 12000))
        self.assertTrue(any('Історична відповідь' in hit[2]
                            for hit in search_memory(self.state, self.proj, 'DRIFTTOKEN7788')))

        # Now external CLI continues Codex session in foreign repo_b WITHOUT running /sessions refresh!
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'turn_context', 'payload': {'cwd': str(self.other)}}) + '\n')

        # 1. Direct FTS5 recall / search_memory MUST immediately revalidate & quarantine tainted history,
        #    while keeping verified user requirement ('USERREQ5544') intact!
        fts_hits = search_memory(self.state, self.proj, 'DRIFTTOKEN7788')
        self.assertFalse(any('Історична відповідь' in hit[2] for hit in fts_hits))
        user_hits = search_memory(self.state, self.proj, 'USERREQ5544')
        self.assertTrue(any('USERREQ5544' in hit[2] for hit in user_hits))
        q_row = self.state.one('SELECT status FROM native_history_quarantine WHERE project_id=? AND agent=? AND session_id=?',
                               (self.proj['id'], 'codex', sid))
        self.assertIsNotNone(q_row)
        self.assertEqual(q_row['status'], 'mixed_workspace')
        # Archived, not destructively deleted from memory_items:
        archived_cnt = self.state.one(
            "SELECT count(*) FROM memory_items WHERE project_id=? AND source=? AND trust='history' AND active=0",
            (self.proj['id'], f'codex/{sid}'),
        )[0]
        self.assertGreaterEqual(archived_cnt, 1)

        # 2. Direct context_prompt for agy MUST NOT include tainted history either (neither via native_history nor FTS5).
        agy_prompt = context_prompt(self.state, self.state.task(tid), {}, 'agy', 12000)
        self.assertNotIn('Історична відповідь DRIFTTOKEN7788', agy_prompt)
        self.assertIn('USERREQ5544', agy_prompt)

        # 3. Put Codex on quota cooldown so run_task immediately selects agy -> verify agy succeeds without tainted history!
        # Re-test from a fresh drift before any prior search_memory call to prove run_task itself revalidates when Codex is blocked:
        sid2 = _uuid(306)
        p2 = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid2}.jsonl'
        self.write_jsonl(p2, [
            {'type': 'session_meta', 'payload': {'id': sid2, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Другий секрет COOLDOWNLEAK9900'}},
        ])
        item2 = [x for x in history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
                 if x.sid == sid2][0]
        tid2 = attach_native(self.state, self.proj, item2, prompt='Перевір COOLDOWNLEAK9900 під час cooldown', cfg=self.cfg)
        with p2.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'turn_context', 'payload': {'cwd': str(self.other)}}) + '\n')
        self.state.block('codex', time.time() + 3600, 'quota')
        rc = run_task(self.state, tid2, self.cfg, order=['codex', 'agy'], full=True, auto_wait=False, wait_seconds=0)
        self.assertEqual(rc, 0)
        self.assertEqual(self.state.task(tid2)['status'], 'done')
        q_row2 = self.state.one('SELECT status FROM native_history_quarantine WHERE project_id=? AND agent=? AND session_id=?',
                                (self.proj['id'], 'codex', sid2))
        self.assertIsNotNone(q_row2)
        self.assertEqual(q_row2['status'], 'mixed_workspace')

        # 4. Section 13: attach_native refuses to mutate binding of an active ('running'/'queued') task from another console.
        sid_ok = _uuid(307)
        p_ok = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_ok}.jsonl'
        self.write_jsonl(p_ok, [
            {'type': 'session_meta', 'payload': {'id': sid_ok, 'cwd': str(self.repo)}},
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Чиста сесія'}},
        ])
        ok_item = [x for x in history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
                   if x.sid == sid_ok][0]
        active_tid = self.state.create(self.proj['id'], 'Активне завдання в іншій консолі')
        self.state.task_status(active_tid, 'queued')
        with self.assertRaises(ValueError):
            attach_native(self.state, self.proj, ok_item, tid=active_tid, cfg=self.cfg)


class SessionCatalogRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.rt = self.base / 'runtime'
        self.rt.mkdir()
        self.state = State(self.rt)
        self.proj = current_project(self.state, self.repo)
        self.cfg = load_config(self.rt)
        self.c_home = self.base / 'codex'
        self.a_home = self.base / 'agy'
        self.cfg['history'] = {'codex_home': str(self.c_home), 'agy_home': str(self.a_home)}

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_catalog_lifecycle_incremental_inode_truncation_compaction_parser_zst_and_ui(self):
        sid = _uuid(101)
        p = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid}.jsonl'
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}}) + '\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Тема Альфа'}}) + '\n',
            encoding='utf-8',
        )

        # 1. Cold scan populates catalog.
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(len(items), 1)
        self.assertEqual(history.LAST_SCAN_STATS.full_scans, 1)
        self.assertEqual(history.LAST_SCAN_STATS.git_subprocesses, 0)

        # 2. Warm scan reads 0 bytes and performs 0 SQLite writes.
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.cache_hits, 1)
        self.assertEqual(history.LAST_SCAN_STATS.bytes_read, 0)
        self.assertEqual(history.LAST_SCAN_STATS.sqlite_writes, 0)

        # 3. Incremental append reads only digest check + appended bytes.
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Запит Бета'}}) + '\n')
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.incremental_hits, 1)
        self.assertEqual(items[0].preview, 'Тема Альфа')
        self.assertEqual(items[0].last_preview, 'Запит Бета')

        # 4. Compaction event forces full re-validation.
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'compacted'}) + '\n')
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.full_scans, 1)
        self.assertEqual(items[0].warnings, 1)

        # 5. Parser version change triggers full re-validation.
        self.state.write('UPDATE session_catalog SET parser_version=1')
        history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.full_scans, 1)

        # 6. Truncation and inode replacement trigger full re-validation.
        replacement = p.with_suffix('.tmp')
        replacement.write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}}) + '\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Нова тема після заміни'}}) + '\n',
            encoding='utf-8',
        )
        os.replace(replacement, p)
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.full_scans, 1)
        self.assertEqual(items[0].preview, 'Нова тема після заміни')

        # 7. Search, sort, privacy toggle (show_previews=False), and detail view.
        self.assertEqual(len(history.discover(str(self.repo), self.cfg, state=self.state,
                                              project_id=self.proj['id'], search_query='Нова тема')), 1)
        self.assertEqual(len(history.discover(str(self.repo), self.cfg, state=self.state,
                                              project_id=self.proj['id'], search_query='відсутній_рядок')), 0)
        buf = io.StringIO()
        no_prev_ui = dict(self.cfg['ui'], show_previews=False)
        with contextlib.redirect_stdout(buf):
            show_native(items, no_prev_ui)
        self.assertNotIn('Нова тема після заміни', buf.getvalue())

        # 8. Compressed .jsonl.zst rollout support + warm cache hit.
        if shutil.which('zstd'):
            sid_z = _uuid(102)
            raw_z = (
                json.dumps({'type': 'session_meta', 'payload': {'id': sid_z, 'cwd': str(self.repo)}}) + '\n'
                + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Стиснена сесія zst'}}) + '\n'
            ).encode('utf-8')
            pz = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_z}.jsonl.zst'
            subprocess.run(['zstd', '-q', '-o', str(pz)], input=raw_z, check=True)
            z_items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
            self.assertIn(sid_z, {x.sid for x in z_items})
            history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
            self.assertGreaterEqual(history.LAST_SCAN_STATS.cache_hits, 2)
            pz.unlink()

        # 9. Deletion prunes catalog row.
        p.unlink()
        self.assertEqual(history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id']), [])
        self.assertEqual(self.state.one('SELECT count(*) FROM session_catalog')[0], 0)

    def test_middle_of_jsonl_edit_plus_append_detected_by_prefix_sha256(self):
        # Section 8 (P0): middle turn_context.cwd outside first 4 KiB and last 4 KiB edited to equal-length foreign path + append.
        repo_a = self.base / 'proj_alpha_same'
        repo_b = self.base / 'proj_bravo_same'
        for d in (repo_a, repo_b):
            d.mkdir()
            subprocess.run(['git', 'init', '-q', str(d)], check=True)
        self.assertEqual(len(str(repo_a)), len(str(repo_b)))
        proj_a = current_project(self.state, repo_a)

        sid = _uuid(401)
        p = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid}.jsonl'
        pad = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
               'content': [{'type': 'output_text', 'text': 'P' * 6000}]}}
        rows = [
            {'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(repo_a)}},
            pad,
            pad,
            {'type': 'turn_context', 'payload': {'cwd': str(repo_a)}},
            pad,
            pad,
            {'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Початковий хід'}},
        ]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')

        # 1. Initial full index marks verified.
        found = history.discover(str(repo_a), self.cfg, state=self.state, project_id=proj_a['id'])
        self.assertEqual([x.sid for x in found], [sid])

        # 2. Tamper middle turn_context.cwd (outside 4 KiB head and 4 KiB boundary) WITHOUT changing byte length, then append a line!
        raw = p.read_bytes()
        needle = json.dumps({'type': 'turn_context', 'payload': {'cwd': str(repo_a)}}).encode('utf-8')
        tampered_line = json.dumps({'type': 'turn_context', 'payload': {'cwd': str(repo_b)}}).encode('utf-8')
        self.assertEqual(len(needle), len(tampered_line))
        idx = raw.index(needle)
        self.assertGreater(idx, history.DIGEST_WINDOW + 1024)
        self.assertGreater(len(raw) - (idx + len(needle)), history.DIGEST_WINDOW + 1024)
        appended = (json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Новий рядок'}}) + '\n').encode('utf-8')
        p.write_bytes(raw[:idx] + tampered_line + raw[idx + len(needle):] + appended)

        # 3. Both discover() and verify_native_resume() MUST detect the prefix SHA-256 mismatch and exclude the session!
        self.assertEqual(history.discover(str(repo_a), self.cfg, state=self.state, project_id=proj_a['id']), [])
        self.assertEqual(history.LAST_SCAN_STATS.incremental_hits, 0)
        self.assertEqual(history.LAST_SCAN_STATS.full_scans, 1)
        ok_r, st_r, _, _ = history.verify_native_resume(self.state, proj_a['id'], str(repo_a), self.cfg, 'codex', sid)
        self.assertFalse(ok_r)
        self.assertEqual(st_r, 'mixed_workspace')

    def test_authoritative_verify_native_resume_catches_forged_stat_middle_edit(self):
        # Even without append and with forged identical mtime_ns, authoritative verify_native_resume checks full prefix_sha256!
        repo_a = self.base / 'auth_alpha_same'
        repo_b = self.base / 'auth_bravo_same'
        for d in (repo_a, repo_b):
            d.mkdir()
            subprocess.run(['git', 'init', '-q', str(d)], check=True)
        proj_a = current_project(self.state, repo_a)
        sid = _uuid(402)
        p = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid}.jsonl'
        pad = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
               'content': [{'type': 'output_text', 'text': 'Q' * 6000}]}}
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(''.join(json.dumps(r) + '\n' for r in [
            {'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(repo_a)}},
            pad,
            {'type': 'turn_context', 'payload': {'cwd': str(repo_a)}},
            pad,
        ]), encoding='utf-8')
        self.assertEqual(len(history.discover(str(repo_a), self.cfg, state=self.state, project_id=proj_a['id'])), 1)
        st_before = p.stat()
        raw = p.read_bytes()
        needle = json.dumps({'type': 'turn_context', 'payload': {'cwd': str(repo_a)}}).encode()
        repl = json.dumps({'type': 'turn_context', 'payload': {'cwd': str(repo_b)}}).encode()
        with p.open('r+b') as wf:
            wf.seek(raw.index(needle))
            wf.write(repl)
        os.utime(p, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        ok_r, st_r, _, _ = history.verify_native_resume(self.state, proj_a['id'], str(repo_a), self.cfg, 'codex', sid)
        self.assertFalse(ok_r)
        self.assertEqual(st_r, 'mixed_workspace')

    def test_small_jsonl_under_and_across_4kib_and_rewrites(self):
        # Section 9: <4 KiB initial, append within 4 KiB, append crossing 4 KiB, >4 KiB append, partial tail, truncation, rewrite.
        sid = _uuid(403)
        p = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid}.jsonl'
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}}) + '\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Малий файл <4KiB'}}) + '\n',
            encoding='utf-8',
        )
        self.assertLess(p.stat().st_size, 1024)
        self.assertEqual(len(history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])), 1)
        self.assertEqual(history.LAST_SCAN_STATS.full_scans, 1)

        # Append staying < 4 KiB -> MUST be incremental hit (fixes min(size, 4096) bug)!
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Досі <4KiB'}}) + '\n')
        self.assertLess(p.stat().st_size, history.DIGEST_WINDOW)
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.incremental_hits, 1)
        self.assertEqual(items[0].last_preview, 'Досі <4KiB')

        # Append crossing 4 KiB boundary -> MUST also be incremental hit!
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                                'content': [{'type': 'output_text', 'text': 'Z' * 5000}]}}) + '\n')
            f.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Перетнули 4KiB'}}) + '\n')
        self.assertGreater(p.stat().st_size, history.DIGEST_WINDOW)
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.incremental_hits, 1)
        self.assertEqual(items[0].last_preview, 'Перетнули 4KiB')

        # Append > 4 KiB again -> incremental hit.
        with p.open('a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Понад 4KiB ще раз'}}) + '\n')
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.incremental_hits, 1)
        self.assertEqual(items[0].last_preview, 'Понад 4KiB ще раз')

        # In-place rewrite (same inode, smaller/different prefix) -> forces full scan.
        p.write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(self.repo)}}) + '\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Переписано на місці'}}) + '\n',
            encoding='utf-8',
        )
        items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(history.LAST_SCAN_STATS.full_scans, 1)
        self.assertEqual(items[0].preview, 'Переписано на місці')

    def test_warm_cache_git_topology_nested_repo_and_symlink_change(self):
        # Section 10: nested directory becomes an independent Git repo & symlink retargets WITHOUT touching JSONL!
        other_repo = self.base / 'other_git'
        other_repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(other_repo)], check=True)

        sub = self.repo / 'packages/sub_mod'
        sub.mkdir(parents=True)
        sid_sub = _uuid(404)
        p_sub = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_sub}.jsonl'
        p_sub.parent.mkdir(parents=True, exist_ok=True)
        p_sub.write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': sid_sub, 'cwd': str(sub)}}) + '\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Підкаталог проєкту'}}) + '\n',
            encoding='utf-8',
        )

        sym_ws = self.base / 'dynamic_ws_link'
        sym_ws.symlink_to(self.repo, target_is_directory=True)
        sid_sym = _uuid(405)
        p_sym = self.c_home / f'sessions/2026/12/rollout-2026-12-15-{sid_sym}.jsonl'
        p_sym.write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': sid_sym, 'cwd': str(sym_ws)}}) + '\n'
            + json.dumps({'type': 'event_msg', 'payload': {'type': 'user_message', 'message': 'Симлінк проєкту'}}) + '\n',
            encoding='utf-8',
        )

        # 1. Cold scan: both sessions are verified.
        sids_1 = {x.sid for x in history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])}
        self.assertEqual(sids_1, {sid_sub, sid_sym})

        # 2. Initialize a brand-new independent Git repository in `sub` AND retarget `sym_ws` to `other_repo` without modifying JSONL!
        subprocess.run(['git', 'init', '-q', str(sub)], check=True)
        sym_ws.unlink()
        sym_ws.symlink_to(other_repo, target_is_directory=True)

        # 3. Warm catalog scan reads 0 JSONL bytes yet immediately re-evaluates known_workspaces -> BOTH excluded!
        warm_items = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual(warm_items, [])
        self.assertEqual(history.LAST_SCAN_STATS.cache_hits, 2)
        self.assertEqual(history.LAST_SCAN_STATS.bytes_read, 0)

        # 4. Remove nested .git -> warm catalog scan immediately restores sid_sub as verified!
        shutil.rmtree(sub / '.git')
        restored = history.discover(str(self.repo), self.cfg, state=self.state, project_id=self.proj['id'])
        self.assertEqual([x.sid for x in restored], [sid_sub])
        self.assertEqual(history.LAST_SCAN_STATS.bytes_read, 0)


class RendererRefinementRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.rt = self.base / 'runtime'
        self.rt.mkdir()
        self.state = State(self.rt)
        self.proj = current_project(self.state, self.repo)
        self.cfg = load_config(self.rt)
        self.cfg['usage']['enabled'] = False
        self.cfg['ui']['animations'] = False
        (self.rt / 'config.json').write_text(json.dumps(self.cfg), encoding='utf-8')
        self.tid = self.state.create(self.proj['id'], 'renderer test')
        self.state.write('UPDATE tasks SET options=? WHERE id=?', (json.dumps({'full': True}), self.tid))

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_parallel_active_tools_registry_and_distinct_outcomes(self):
        self.cfg['ui']['mode'] = 'compact'
        out = TTYBuffer()
        with patch.dict(os.environ, {'TERM': 'xterm'}), contextlib.redirect_stdout(out):
            os.environ.pop('NO_COLOR', None)
            with ui.Renderer(self.state, self.tid, False, self.cfg) as display:
                display.render(ui.UIEvent('tool_started', 'Gradle build · системна команда', 'codex', 1,
                                          tool_id='t1', tool_name='termux_command', operation_type='command'))
                display.render(ui.UIEvent('tool_started', 'search_files · інструмент', 'codex', 1,
                                          tool_id='t2', tool_name='search_files', operation_type='search'))
                display.render(ui.UIEvent('tool_started', 'read_file · інструмент', 'codex', 1,
                                          tool_id='t3', tool_name='read_file', operation_type='read'))
                # Duplicate tool_started with same (run, tool_id) is ignored.
                display.render(ui.UIEvent('tool_started', 'Gradle build · системна команда', 'codex', 1,
                                          tool_id='t1', tool_name='termux_command', operation_type='command'))
                self.assertEqual(len(display.active_tools), 3)
                self.assertIn('Gradle build', display.format_activity(width=52))
                self.assertIn('ще 2 операції', display.format_activity(width=52))
                self.assertIn('search_files', display.format_activity(width=110))

                # Complete search out-of-order: Gradle build MUST remain active!
                display.render(ui.UIEvent('tool_completed', 'search_files · інструмент · виконано', 'codex', 1,
                                          tool_id='t2', tool_name='search_files', operation_type='search', result='ok'))
                self.assertIn('Gradle build', display.activity)
                self.assertIn('ще 1 операція', display.format_activity(width=52))

                # Timeout & cancelled are never aggregated into successful counts.
                display.render(ui.UIEvent('tool_failed', 'Gradle build · тайм-аут', 'codex', 1,
                                          tool_id='t1', tool_name='termux_command', operation_type='command', result='timeout'))
                display.render(ui.UIEvent('tool_failed', 'read_file · скасовано', 'codex', 1,
                                          tool_id='t3', tool_name='read_file', operation_type='read', result='cancelled'))
                self.assertEqual(display.activity, '')
        rendered = out.getvalue()
        self.assertIn('тайм-аут', rendered)
        self.assertIn('скасовано', rendered)

    def test_streaming_assistant_delta_split_secrets_and_protocol_markers(self):
        self.cfg['ui']['mode'] = 'compact'
        out = TTYBuffer()
        with patch.dict(os.environ, {'TERM': 'xterm'}), contextlib.redirect_stdout(out):
            os.environ.pop('NO_COLOR', None)
            with ui.Renderer(self.state, self.tid, False, self.cfg) as display:
                display.render(ui.UIEvent('assistant_delta', 'hel', 'codex', 1, 'gpt-6', key='m1'))
                # Interleaved tool_started and quota_updated must not break 'hello'!
                display.render(ui.UIEvent('tool_started', 'read_file', 'codex', 1, tool_id='x1', tool_name='read_file'))
                display.render(ui.UIEvent('quota_updated', 'ok', 'codex', 1))
                display.render(ui.UIEvent('assistant_delta', 'lo ', 'codex', 1, 'gpt-6', key='m1'))
                display.render(ui.UIEvent('assistant_delta', 'https://example.com/a_b?x=1\n', 'codex', 1, 'gpt-6', key='m1'))
                # Split secret + split ANSI across deltas:
                display.render(ui.UIEvent('assistant_delta', 'Key: sk-123456', 'codex', 1, 'gpt-6', key='m1'))
                display.render(ui.UIEvent('assistant_delta', '7890abcdef1234 \x1b[', 'codex', 1, 'gpt-6', key='m1'))
                display.render(ui.UIEvent('assistant_delta', '31mclean\n', 'codex', 1, 'gpt-6', key='m1'))
                # Markdown code block containing ORCHESTRATOR_STATUS: DONE must NOT be hidden!
                code_doc = '```python\ndef f():\n    return "ORCHESTRATOR_STATUS: DONE"\n```\n'
                display.render(ui.UIEvent('assistant_delta', code_doc, 'codex', 1, 'gpt-6', key='m1'))
                # Real trailing protocol markers ARE translated in compact mode:
                display.render(ui.UIEvent('assistant_delta', 'HANDOFF_ACK: 0123456789abcdef01234567\n', 'codex', 1, 'gpt-6', key='m1'))
                display.render(ui.UIEvent('assistant_delta', 'ORCHESTRATOR_STATUS: DONE\n', 'codex', 1, 'gpt-6', key='m1'))
                display.render(ui.UIEvent('tool_completed', 'read_file', 'codex', 1, tool_id='x1', tool_name='read_file'))
                # Final assistant_message must NOT duplicate already-streamed body!
                full = ('hello https://example.com/a_b?x=1\nKey: [приховано] clean\n'
                        + code_doc + 'HANDOFF_ACK: 0123456789abcdef01234567\nORCHESTRATOR_STATUS: DONE\n')
                display.render(ui.UIEvent('assistant_message', full, 'codex', 1, 'gpt-6', key='final'))
        plain_out = ui.ANSI.sub('', out.getvalue())
        self.assertIn('hello https://example.com/a_b?x=1', plain_out)
        self.assertEqual(plain_out.count('hello https://example.com/a_b?x=1'), 1)
        self.assertNotIn('sk-123456', plain_out)
        self.assertIn('Key: [приховано] clean', plain_out)
        self.assertIn('    return "ORCHESTRATOR_STATUS: DONE"', plain_out)
        self.assertNotIn('HANDOFF_ACK:', plain_out)
        self.assertIn('Передавання контексту підтверджено.', plain_out)
        self.assertIn('Завдання завершено.', plain_out)

    def test_pty_widths_32_to_112_and_idle_termios_restore(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.set_blocking(master, False)
        self.cfg['ui']['mode'] = 'compact'
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream, contextlib.redirect_stdout(stream), patch.dict(os.environ, {'TERM': 'xterm'}):
            os.environ.pop('NO_COLOR', None)

            def set_width(w):
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, w, 0, 0))
                return os.get_terminal_size(slave)

            with ui.Renderer(self.state, self.tid, True, self.cfg) as display:
                display.render(ui.UIEvent('tool_started', 'termux_command · команда Termux', 'codex', 1,
                                          tool_id='c1', tool_name='termux_command', operation_type='command'))
                _ = _drain_pty(master, timeout=0.05)
                prev_rows = list(display.previous_rows)
                prev_phys = sum(max(1, (w0 + max(1, display.previous_term_width) - 1) // max(1, display.previous_term_width))
                                for w0 in display.previous_widths) if hasattr(display, 'previous_term_width') else None
                for w in (32, 38, 44, 52, 80, 96, 112):
                    with patch('shutil.get_terminal_size', return_value=set_width(w)):
                        rows = display.panel()
                        self.assertTrue(rows)
                        self.assertTrue(all(ui.cells(r) < w for r in rows), f'overflow at width={w}: {rows}')
                        new_phys = sum(max(1, (ui.cells(r) + w - 1) // w) for r in rows)
                        expect_redraw = (rows != prev_rows) or (prev_phys is not None and new_phys != prev_phys)
                        display.last_tick = 0
                        display.tick()
                        stream.flush()
                    chunk = _drain_pty(master, timeout=0.04)
                    if expect_redraw:
                        self.assertTrue(chunk, f'expected panel output at width={w}')
                    else:
                        # Unchanged rows with identical wrap count legitimately skip redundant PTY redraw.
                        self.assertEqual(chunk, b'', f'expected deduplicated no-op tick at width={w}')
                    prev_rows = list(rows)
                    prev_phys = new_phys
            stream.flush()
            _ = _drain_pty(master, timeout=0.04)

        # Verify idle() does NOT consume the first typed UTF-8/emoji keystroke and restores ECHO | ICANON!
        orig_attrs = termios.tcgetattr(slave)
        os.write(master, 'Привіт 🌱\n'.encode('utf-8'))
        meter = usage.Monitor(self.rt, self.cfg)
        try:
            with os.fdopen(os.dup(slave), 'r', encoding='utf-8') as sin, \
                 os.fdopen(os.dup(slave), 'w', encoding='utf-8') as sout, \
                 patch.object(sys, 'stdin', sin), \
                 contextlib.redirect_stdout(sout), \
                 patch.dict(os.environ, {'TERM': 'xterm'}):
                os.environ.pop('NO_COLOR', None)
                ui.idle(self.cfg['ui'], meter, lambda: 'ctx')
                sout.flush()
                _ = _drain_pty(master, timeout=0.04)
                after_attrs = termios.tcgetattr(slave)
                self.assertEqual(after_attrs[3] & (termios.ICANON | termios.ECHO),
                                 orig_attrs[3] & (termios.ICANON | termios.ECHO))
                line = sin.readline()
                self.assertEqual(line, 'Привіт 🌱\n')
        finally:
            meter.close()

    def test_pty_tick_dedup_state_change_and_writer_backpressure(self):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.set_blocking(master, False)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 80, 0, 0))
        self.cfg['ui']['mode'] = 'compact'
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream, contextlib.redirect_stdout(stream), patch.dict(os.environ, {'TERM': 'xterm'}):
            os.environ.pop('NO_COLOR', None)
            with patch('shutil.get_terminal_size', return_value=os.terminal_size((80, 24))), \
                 patch('orchestrator.renderer.time.time', return_value=time.time()):
                with ui.Renderer(self.state, self.tid, True, self.cfg) as display:
                    self.assertTrue(display.dynamic, f'PTY not dynamic: mode={display.mode}, TERM={os.getenv("TERM")}')
                    # 1. First redraw prints panel.
                    display.last_tick = 0
                    display.tick()
                    stream.flush()
                    first = _drain_pty(master, timeout=0.05)
                    self.assertTrue(first)
                    self.assertIn('FULL ACCESS', ui.ANSI.sub('', first.decode('utf-8', 'replace')))

                    # 2. Repeated tick with unchanged panel prints nothing and never hangs.
                    display.last_tick = 0
                    display.tick()
                    stream.flush()
                    second = _drain_pty(master, timeout=0.04)
                    self.assertEqual(second, b'')

                    # 3. State change triggers a fresh redraw.
                    display.render(ui.UIEvent('tool_started', 'Gradle build · системна команда', 'codex', 1,
                                              tool_id='b1', tool_name='termux_command', operation_type='command'))
                    display.last_tick = 0
                    display.tick()
                    stream.flush()
                    third = _drain_pty(master, timeout=0.05)
                    self.assertIn('Gradle build', ui.ANSI.sub('', third.decode('utf-8', 'replace')))

                    # 4. Large streaming burst with concurrent reader never deadlocks PTY buffer.
                    collected = bytearray()
                    stop_reader = threading.Event()

                    def reader_loop():
                        while not stop_reader.is_set():
                            part = _drain_pty(master, timeout=0.02, max_total=0.2)
                            if part:
                                collected.extend(part)

                    reader = threading.Thread(target=reader_loop, daemon=True)
                    reader.start()
                    try:
                        for idx in range(250):
                            display.render(ui.UIEvent('assistant_delta', f'рядок-{idx}-{"x" * 120}\n', 'codex', 1, 'gpt-6', key='burst'))
                        stream.flush()
                    finally:
                        stop_reader.set()
                        reader.join(timeout=3)
                    self.assertFalse(reader.is_alive())
                    collected.extend(_drain_pty(master, timeout=0.05))
                    self.assertIn('рядок-249-', collected.decode('utf-8', 'replace'))

    def test_system_warning_preserves_parallel_active_tools_and_multi_message_stream(self):
        # Sections 18 & 19: system_warning must NOT clear active_tools, and interleaved message_ids keep isolated holdbacks & bounded memory.
        self.cfg['ui']['mode'] = 'compact'
        out = TTYBuffer()
        with patch.dict(os.environ, {'TERM': 'xterm'}), contextlib.redirect_stdout(out):
            os.environ.pop('NO_COLOR', None)
            with ui.Renderer(self.state, self.tid, False, self.cfg) as display:
                display.render(ui.UIEvent('tool_started', 'Gradle build · системна команда', 'codex', 1,
                                          tool_id='g1', tool_name='termux_command', operation_type='command'))
                display.render(ui.UIEvent('tool_started', 'search_files · інструмент', 'codex', 1,
                                          tool_id='s1', tool_name='search_files', operation_type='search'))
                display.render(ui.UIEvent('system_warning', 'Квота Codex ≤ 15% або спостереження застаріле', 'codex', 1))
                # Active tools MUST still contain both Gradle and search_files!
                self.assertEqual(len(display.active_tools), 2)
                display.render(ui.UIEvent('tool_completed', 'search_files · виконано', 'codex', 1,
                                          tool_id='s1', tool_name='search_files', operation_type='search', result='ok'))
                self.assertEqual(len(display.active_tools), 1)
                self.assertIn('Gradle build', display.activity)

                # Two interleaved message_ids in the same run: m1 holds partial secret 'sk-123456', m2 prints normally, m1 completes secret!
                display.render(ui.UIEvent('assistant_delta', 'Msg1: sk-123456', 'codex', 1, 'gpt-6', key='m1'))
                display.render(ui.UIEvent('assistant_delta', 'Msg2: звичайний рядок без переносу', 'codex', 1, 'gpt-6', key='m2'))
                display.render(ui.UIEvent('assistant_delta', '7890abcdef123456\n', 'codex', 1, 'gpt-6', key='m1'))
                # Bounded stream buffers: push 50 distinct keys and verify OrderedDict cap <= MAX_STREAM_KEYS.
                for idx in range(50):
                    display.render(ui.UIEvent('assistant_delta', f'k{idx}\n', 'codex', 1, 'gpt-6', key=f'k_{idx}'))
                self.assertLessEqual(len(display._streamed_by_key), ui.MAX_STREAM_KEYS)
                display.render(ui.UIEvent('tool_completed', 'Gradle build · виконано', 'codex', 1,
                                          tool_id='g1', tool_name='termux_command', operation_type='command', result='ok'))
                self.assertEqual(display.activity, '')

        plain = ui.ANSI.sub('', out.getvalue())
        self.assertIn('Квота Codex ≤ 15%', plain)
        self.assertNotIn('sk-123456', plain)
        self.assertIn('[приховано]', plain)
        self.assertIn('Msg2: звичайний рядок без переносу', plain)

    def test_pty_silent_fd_deadline_and_physical_wrap_resize(self):
        # Sections 4 & 20: bounded deadline read on silent PTY + forced redraw when terminal resize changes physical wrap count.
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        t0 = time.monotonic()
        empty = _drain_pty(master, timeout=0.05, max_total=0.2)
        elapsed = time.monotonic() - t0
        self.assertEqual(empty, b'')
        self.assertLess(elapsed, 0.8)

        self.cfg['ui']['mode'] = 'compact'
        with os.fdopen(os.dup(slave), 'w', encoding='utf-8') as stream, contextlib.redirect_stdout(stream), patch.dict(os.environ, {'TERM': 'xterm'}):
            os.environ.pop('NO_COLOR', None)
            with ui.Renderer(self.state, self.tid, True, self.cfg) as display:
                with patch('shutil.get_terminal_size', return_value=os.terminal_size((80, 24))):
                    display.last_tick = 0
                    display.tick()
                    stream.flush()
                _ = _drain_pty(master, timeout=0.04)
                # Simulate a pre-existing wide row (e.g. 60 cells printed at width=80) while panel() returns identical logical row at width=50,
                # where physical wrap of the old 60-cell row changed from 1 line (at 80) to 2 lines (at 50)!
                fixed_rows = [('A' * 60, False)]
                display.previous_rows = ['A' * 60]
                display.previous_widths = [60]
                display.previous_term_width = 80
                display.lines = 1
                with patch.object(display, '_panel_with_meta', return_value=(fixed_rows, 'codex')), \
                     patch('shutil.get_terminal_size', return_value=os.terminal_size((50, 24))):
                    display.last_tick = 0
                    display.tick()
                    stream.flush()
                redraw_bytes = _drain_pty(master, timeout=0.05)
                self.assertTrue(redraw_bytes, 'expected redraw when physical wrap geometry changed from 1 to 2 lines')


class UsageMonitorV2Regressions(unittest.TestCase):
    def test_failed_refresh_indicator_scope_change_compaction_and_clean_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c_home = root / 'codex_home'
            c_home.mkdir()
            auth_file = c_home / 'auth.json'
            auth_file.write_text('{"placeholder":"account-1"}', encoding='utf-8')
            cfg = load_config(root)
            cfg['history'] = {'codex_home': str(c_home), 'agy_home': str(root / 'agy_home')}
            cfg['agents']['codex']['env']['CODEX_HOME'] = str(c_home)
            native_gate = patch.object(usage, 'standard', return_value=True)
            native_gate.start()
            self.addCleanup(native_gate.stop)

            mon = usage.Monitor(root, cfg)
            self.addCleanup(mon.close)
            now = time.time()
            fresh_70 = usage.UsageSnapshot('codex', 'Codex', '5h', 70.0, now + 3600, now, now + 180, 'account/rateLimits/read')
            with patch.object(usage, 'probe', return_value=[fresh_70]):
                mon.update('codex', True)

            compact_ok = '\n'.join(mon.compact(100))
            self.assertIn('5h:70%', compact_ok)
            self.assertNotIn('70% !', compact_ok)

            # Failed subsequent refresh preserves observed_at, sets '70% !', and reports consistent details.
            with patch('time.time', return_value=now + 20), patch.object(usage, 'probe', side_effect=TimeoutError('probe timed out')):
                mon.update('codex', True)
            snaps = list(mon.rows())
            self.assertEqual(len(snaps), 1)
            self.assertEqual(snaps[0].observed_at, now)
            with patch('time.time', return_value=now + 25):
                compact_deg = '\n'.join(mon.compact(100))
                details_deg = '\n'.join(mon.details())
            self.assertIn('5h:70% !', compact_deg)
            self.assertIn('спостереження: наявне', details_deg)
            self.assertIn('остання спроба: failed (timeout)', details_deg)

            # Stale measurement shows '~70%'.
            with patch('time.time', return_value=now + 400):
                self.assertIn('5h:~70%', '\n'.join(mon.compact(100)))

            # Account/profile change (auth.json modified/replaced) invalidates old account's cached 70% immediately!
            auth_file.write_text('{"placeholder":"account-2-longer"}', encoding='utf-8')
            self.assertEqual(list(mon.rows()), [])
            self.assertIn('5h:?', '\n'.join(mon.compact(100)))

            # Disabled bucket -> 'N/A', 0% -> '0%'.
            dis_snap = usage.UsageSnapshot('agy', 'Gemini Models', '5h', None, None, now, now + 180, 'agy', quality='disabled')
            zero_snap = usage.UsageSnapshot('agy', 'Gemini Models', 'weekly', 0.0, now + 900, now, now + 180, 'agy')
            with patch.object(usage, 'probe', return_value=[dis_snap, zero_snap]):
                mon.update('agy', True)
            agy_compact = '\n'.join(mon.compact(100))
            self.assertIn('Gemini 5h:N/A тиж:0%', agy_compact)

            # Codex context compaction pending state: never reuse pre-compaction context tokens.
            repo = root / 'repo'
            repo.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            sid = _uuid(202)
            rollout = c_home / f'sessions/2026/12/15/rollout-2026-12-15T12-00-00-{sid}.jsonl'
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(
                json.dumps({'type': 'session_meta', 'payload': {'id': sid, 'cwd': str(repo)}}) + '\n'
                + json.dumps({'timestamp': '2026-12-15T10:00:00Z', 'type': 'event_msg',
                              'payload': {'type': 'token_count', 'info': {'model_context_window': 258400,
                                          'total_token_usage': {'total_tokens': 500000},
                                          'last_token_usage': {'total_tokens': 42000}}}}) + '\n'
                + json.dumps({'type': 'compacted'}) + '\n',
                encoding='utf-8',
            )
            self.assertEqual(mon.context({'agent': 'codex', 'session_id': sid}, str(repo)), 'unknown (після compaction)')
            with rollout.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'timestamp': '2026-12-15T10:05:00Z', 'type': 'event_msg',
                                    'payload': {'type': 'token_count', 'info': {'model_context_window': 258400,
                                                'total_token_usage': {'total_tokens': 515000},
                                                'last_token_usage': {'total_tokens': 15000}}}}) + '\n')
            mon.sample_time = 0
            ctx_str = mon.context({'agent': 'codex', 'session_id': sid}, str(repo))
            self.assertIn('≈15000/258400', ctx_str)
            self.assertEqual(mon.sample.get('provenance'), 'rollout:token_count.last_token_usage')
            self.assertEqual(mon.context({'agent': 'agy', 'session_id': sid}, str(repo)), 'unknown (?)')

    def test_codex_app_server_env_codex_home_and_profile_flags(self):
        # Section 14: codex_limits via usage.probe receives configured CODEX_HOME + safe profile flags, no exec-only flags or ambient API keys.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            custom_home = root / 'custom_codex_profile'
            custom_home.mkdir()
            env_dump = root / 'observed_child_env.json'
            fake_codex = root / 'fake_codex.py'
            fake_codex.write_text(
                "import json, os, sys\n"
                "from pathlib import Path\n"
                f"Path({str(env_dump)!r}).write_text(json.dumps({{\n"
                "    'argv': sys.argv[1:],\n"
                "    'CODEX_HOME': os.environ.get('CODEX_HOME'),\n"
                "    'CUSTOM_PROFILE_VAR': os.environ.get('CUSTOM_PROFILE_VAR'),\n"
                "    'OPENAI_API_KEY': os.environ.get('OPENAI_API_KEY'),\n"
                "}))\n"
                "for op in ('initialize', 'initialized', 'account/rateLimits/read'):\n"
                "    m = json.loads(sys.stdin.readline())\n"
                "    if 'id' in m:\n"
                "        print(json.dumps({'id': m['id'], 'result': {'rateLimits': {'primary': {'usedPercent': 25, 'windowDurationMins': 300}}}}), flush=True)\n",
                encoding='utf-8',
            )
            cfg = load_config(root)
            cfg['history'] = {'codex_home': str(custom_home), 'agy_home': str(root / 'agy')}
            cfg['agents']['codex'] = {
                'command': [sys.executable, str(fake_codex)],
                'extra_args': ['--profile', 'work', '--full-auto', '--sandbox', 'workspace-write', '-c', 'model="gpt-6"'],
                'env': {'CUSTOM_PROFILE_VAR': 'profile_ok', 'CODEX_HOME': str(custom_home)},
            }
            extra_lock_fd = os.open(root / 'dummy.lock', os.O_CREAT | os.O_RDWR, 0o600)
            self.addCleanup(os.close, extra_lock_fd)
            with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture-key'}):
                snaps = usage.probe('codex', 180, cfg=cfg, root=root)
            self.assertEqual(len(snaps), 1)
            self.assertEqual(snaps[0].remaining_percent, 75.0)
            captured = json.loads(env_dump.read_text(encoding='utf-8'))
            self.assertEqual(captured['CODEX_HOME'], str(custom_home))
            self.assertEqual(captured['CUSTOM_PROFILE_VAR'], 'profile_ok')
            self.assertIsNone(captured['OPENAI_API_KEY'])
            self.assertEqual(captured['argv'], ['--profile', 'work', '-c', 'model="gpt-6"', 'app-server', '--listen', 'stdio://'])

    def test_legacy_scopeless_cache_invalidated_on_upgrade(self):
        # Section 15: legacy 1.1.0-dev cache without account_scope or cache_version MUST be invalidated immediately.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root)
            mon = usage.Monitor(root, cfg)
            self.addCleanup(mon.close)
            now = time.time()
            legacy_payload = {
                'attempted': now,
                'status': 'ok',
                'errors': 0,
                'rows': [
                    {
                        'provider': 'codex',
                        'family': 'Codex',
                        'window': '5h',
                        'remaining_percent': 88.0,
                        'reset_at': now + 3600,
                        'observed_at': now,
                        'expires_at': now + 180,
                        'source': 'account/rateLimits/read',
                        'quality': 'reported',
                        'scope': 'current CLI account',
                    }
                ],
            }
            (mon.root / 'codex.json').write_text(json.dumps(legacy_payload), encoding='utf-8')
            self.assertEqual(list(mon.rows()), [])
            self.assertIn('Codex 5h:?', '\n'.join(mon.compact(100)))

    def test_shared_agy_usage_preserves_authentic_observed_at_across_monitor_and_routing(self):
        # Section 16: 4s single-flight cache hit returns ProbeResult(from_cache=True) with original observed_at in both Monitor and routing.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'
            repo.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            a_home = root / 'agy_home'
            a_home.mkdir()
            calls_log = root / 'agy_calls.log'
            fake_agy = root / 'fake_agy.py'
            fake_agy.write_text(
                "import json, os, sys, time\n"
                "args = sys.argv[1:]\n"
                "if args == ['--help']:\n"
                "    print('usage  Show quota'); sys.exit(0)\n"
                "if args == ['models']:\n"
                "    print('gemini-4-carbon\\tGemini'); sys.exit(0)\n"
                "if args == ['usage', '--json']:\n"
                f"    with open({str(calls_log)!r}, 'a') as f: f.write(os.environ.get('AGY_HOME', '') + '\\n')\n"
                "    now = time.time()\n"
                "    print(json.dumps({'groups': [{'name': 'Gemini Models', 'buckets': ["
                "{'window': '5h', 'remaining_fraction': 0.65, 'reset_time': now + 3600}, "
                "{'window': 'weekly', 'remaining_fraction': 0.80, 'reset_time': now + 86400}]}]})); sys.exit(0)\n"
                "sys.exit(1)\n",
                encoding='utf-8',
            )
            state = State(root)
            self.addCleanup(state.close)
            cfg = load_config(root)
            cfg['history'] = {'codex_home': str(root / 'codex'), 'agy_home': str(a_home)}
            cfg['agents']['agy'] = {'command': [sys.executable, str(fake_agy)], 'extra_args': [], 'env': {'AGY_HOME': str(a_home)}}

            r1 = usage.shared_agy_usage(root, cfg['agents']['agy'], cwd=repo, coalesce_seconds=10.0, cfg=cfg)
            self.assertIsInstance(r1, usage.ProbeResult)
            self.assertFalse(r1.from_cache)
            t_orig = r1.observed_at
            time.sleep(0.08)

            r2 = usage.shared_agy_usage(root, cfg['agents']['agy'], cwd=repo, coalesce_seconds=10.0, cfg=cfg)
            self.assertTrue(r2.from_cache)
            self.assertEqual(r2.observed_at, t_orig)
            self.assertGreater(r2.attempted_at, t_orig)
            self.assertEqual(len(calls_log.read_text(encoding='utf-8').splitlines()), 1)
            self.assertEqual(calls_log.read_text(encoding='utf-8').strip(), str(a_home))

            # Both usage.probe and routing.measured_routes preserve t_orig without refreshing observed_at!
            snaps = usage.probe('agy', 180, cfg=cfg, root=root)
            self.assertAlmostEqual(snaps[0].observed_at, t_orig, places=6)
            # Use the actual routing path, including model discovery and DB writes.
            routes = routing.measured_routes(state, cfg, repo)
            self.assertTrue(routes)
            self.assertEqual(routes[0][1], 'gemini-4-carbon')
            self.assertEqual(routes.observed_at, t_orig)
            db_obs = state.all("SELECT observed FROM quota_observations WHERE route='agy:Gemini Models'")
            self.assertEqual(len(db_obs), 2)
            self.assertTrue(all(r[0] == t_orig for r in db_obs))
            self.assertEqual(len(calls_log.read_text(encoding='utf-8').splitlines()), 1)
            # A new account/profile cannot reuse the first raw probe.
            (a_home / 'accounts.json').write_text('{}', encoding='utf-8')
            new = usage.shared_agy_usage(root, cfg['agents']['agy'], cwd=repo, cfg=cfg)
            self.assertFalse(new.from_cache)
            self.assertNotEqual(new.scope, r1.scope)
            self.assertEqual(len(calls_log.read_text(encoding='utf-8').splitlines()), 2)

    def test_monitor_close_terminates_active_probes_without_orphans(self):
        # Section 17: Monitor.close() during hung codex app-server & hung agy --help finishes fast and kills child process groups.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pid_dir = root / 'pids'
            pid_dir.mkdir()
            hung_codex = root / 'hung_codex.py'
            hung_codex.write_text(
                "import os, time\n"
                f"open({str(pid_dir / 'codex.pid')!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(30)\n",
                encoding='utf-8',
            )
            hung_agy = root / 'hung_agy.py'
            hung_agy.write_text(
                "import os, time\n"
                f"open({str(pid_dir / 'agy.pid')!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(30)\n",
                encoding='utf-8',
            )
            cfg = load_config(root)
            cfg['agents']['codex'] = {'command': [sys.executable, str(hung_codex)], 'extra_args': [], 'env': {}}
            cfg['agents']['agy'] = {'command': [sys.executable, str(hung_agy)], 'extra_args': [], 'env': {}}
            mon = usage.Monitor(root, cfg)
            with patch.object(usage, 'standard', return_value=True):
                mon.refresh(force=True)
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if (pid_dir / 'codex.pid').exists() and (pid_dir / 'agy.pid').exists():
                        break
                    time.sleep(0.03)
                self.assertTrue((pid_dir / 'codex.pid').exists())
                self.assertTrue((pid_dir / 'agy.pid').exists())
                c_pid = int((pid_dir / 'codex.pid').read_text().strip())
                a_pid = int((pid_dir / 'agy.pid').read_text().strip())

                t0 = time.monotonic()
                mon.close()
                close_elapsed = time.monotonic() - t0
                self.assertLess(close_elapsed, 1.5)

            for child_pid in (c_pid, a_pid):
                dead = False
                for _ in range(20):
                    try:
                        os.kill(child_pid, 0)
                        time.sleep(0.03)
                    except ProcessLookupError:
                        dead = True
                        break
                self.assertTrue(dead, f'orphan probe child PID {child_pid} still alive after Monitor.close()')


if __name__ == '__main__':
    unittest.main()
