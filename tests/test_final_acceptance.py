"""Offline acceptance regressions for beta.1.1; no provider requests."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from orchestrator import usage, routing
from orchestrator.adapters import parse
from orchestrator.engine import env_for, load_config
from orchestrator.quota import parse_usage, strip_agy_startup

STARTUP = ('ERROR: logging before google.Init: I1216 03:09:53.718373       1 '
           'server_zerog.go:46] Initialized Android local timezone to Europe/Kiev\n')


class FinalAcceptance(unittest.TestCase):
    def test_effective_scope_both_providers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = load_config(root)
            for provider, credential in [('codex', 'auth.json'), ('agy', 'accounts.json')]:
                with self.subTest(provider=provider):
                    old, actual = root / (provider+'-history'), root / (provider+'-actual')
                    old.mkdir(); actual.mkdir()
                    cfg['history'][provider+'_home'] = str(old)
                    spec = cfg['agents'][provider]
                    spec['env'][provider.upper()+'_HOME'] = str(actual)
                    a = usage.account_scope(provider, cfg)[0]
                    (old / credential).write_text('{}')
                    self.assertEqual(usage.account_scope(provider, cfg)[0], a)
                    (actual / credential).write_text('{}')
                    self.assertNotEqual(usage.account_scope(provider, cfg)[0], a)
                    self.assertEqual(usage._probe_env(spec), env_for(spec))
                    # A changed ambient home must also invalidate a standard profile.
                    spec['env'].clear()
                    with patch.dict(os.environ, {provider.upper()+'_HOME':str(old)}):
                        b = usage.account_scope(provider, cfg)[0]
                    with patch.dict(os.environ, {provider.upper()+'_HOME':str(actual)}):
                        self.assertNotEqual(usage.account_scope(provider, cfg)[0], b)

    def test_unsupported_timeout_invalid_then_valid_routes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); cfg = load_config(root)
            cfg['agents']['agy']['command'] = [sys.executable, str(root/'fake.py')]
            responses = [NotImplementedError('unsupported'), TimeoutError('timeout'), ValueError('invalid JSON'),
                         usage.ProbeResult(json.dumps({'groups':[{'name':'Gemini Models','buckets':[
                             {'window':'5h','remaining_fraction':.4}, {'window':'weekly','remaining_fraction':.7}]}]}),
                             123., 122., 'scope', 'test', False)]
            with patch.object(routing,'models_for',return_value=['gemini-test']), \
                 patch.object(usage,'shared_agy_usage',side_effect=responses):
                for _ in range(3):
                    self.assertEqual(routing.probe_routes(cfg,root,root), [])
                routes = routing.probe_routes(cfg,root,root)
                self.assertEqual(routes[0][1], 'gemini-test')
                self.assertEqual(routes.observed_at, 123.)

    def test_startup_diagnostic_is_specific(self):
        self.assertEqual(strip_agy_startup(STARTUP+'1.5.25\n'), '1.5.25\n')
        real_error = 'ERROR: logging before google.Init: authentication failed\n'
        self.assertEqual(strip_agy_startup(STARTUP+real_error), real_error)
        self.assertEqual(parse('agy',[],STARTUP+'HTTP 429 retry-after: 30',1).kind,'rate_limit')
        self.assertNotIn('server_zerog',parse('agy',[],STARTUP,1).error)
        self.assertEqual(routing.parse_models(STARTUP+'{"models":[{"id":"gemini-test"}]}'), ['gemini-test'])
        raw = json.dumps({'groups':[{'name':'Gemini Models','buckets':[
            {'window':'5h','remaining_fraction':.4},{'window':'weekly','remaining_fraction':.7}]}]})
        self.assertEqual(parse_usage(STARTUP+raw),parse_usage(raw))
        with self.assertRaises(ValueError): parse_usage(real_error+raw)

    def test_agy_readonly_version_gate_and_noise(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cfg=load_config(root); script=root/'fake.py'; log=root/'calls'
            spec=cfg['agents']['agy']; spec['command']=[sys.executable,str(script)]
            spec['env']={'AGY_HOME':str(root/'profile')}
            script.write_text(f'''import json,sys,os
args=sys.argv[1:]
with open({str(log)!r},'a') as f: f.write(json.dumps(args)+'\\n')
print({STARTUP!r},file=sys.stderr,end='')
if args==['--help']: print('help only')
elif args==['--version']: print(os.environ.get('FIXTURE_VERSION','1.5.25'))
elif args==['-p','/usage','--output-format','json']:
 print({STARTUP!r},end='')
 print(json.dumps(dict(status='SUCCESS',num_turns=0,command=dict(name='usage',data=dict(groups=[dict(name='Gemini Models',buckets=[dict(window='5h',remaining_fraction=.4),dict(window='weekly',remaining_fraction=.7)])])))))
else: sys.exit(2)
''')
            res=usage.shared_agy_usage(root,spec,cfg=cfg)
            self.assertEqual(res.source,'agy -p /usage')
            self.assertTrue(parse_usage(res.raw_data))
            spec['env']['FIXTURE_VERSION']='99.0.0'
            with self.assertRaises(NotImplementedError): usage.shared_agy_usage(root,spec,cfg=cfg)
            calls=[json.loads(x) for x in log.read_text().splitlines()]
            self.assertEqual(calls.count(['-p','/usage','--output-format','json']),1)

    def test_monitor_typeerror_does_not_retry_default_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); cfg = load_config(root)
            mon = usage.Monitor(root, cfg)
            try:
                with patch.object(usage, 'probe', side_effect=TypeError('bad response')) as probe:
                    mon.update('codex', True)
                self.assertEqual(probe.call_count, 1)
                self.assertIs(probe.call_args.kwargs['cfg'], cfg)
                self.assertEqual(mon.cached('codex')['last_attempt_status'], 'failed')
            finally:
                mon.close()

    def test_legacy_usage_malformed_envelope_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cfg=load_config(root)
            for raw in ('[]', '{"num_turns":0,"command":null}', '{"num_turns":true,"command":{"name":"usage"}}'):
                with self.subTest(raw=raw), patch.object(usage,'_run_readonly_cli',side_effect=[(0,'help',''),(0,'1.5.25',''),(0,raw,'')]):
                    with self.assertRaises(ValueError):
                        usage.shared_agy_usage(root,cfg=cfg)
                    self.assertFalse((root/'usage-probe/agy-raw.json').exists())

    def test_scope_change_between_cache_and_probe_discards_old_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cfg=load_config(root); mon=usage.Monitor(root,cfg)
            try:
                old={'account_scope':'old-scope','rows':[{'remaining_percent':72}],
                     'status':'ok','attempted':time.time(),'errors':0}
                with patch.object(mon,'cached',return_value=old), \
                     patch.object(usage,'probe',side_effect=TimeoutError('timeout')) as probe:
                    mon.update('codex', True)
                self.assertEqual(probe.call_count,1)
                self.assertEqual(mon.cached('codex')['rows'],[])
            finally: mon.close()

    def test_agy_real_stderr_error_not_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cfg=load_config(root)
            with patch.object(usage,'_run_readonly_cli',return_value=(0,'usage  Show quota',STARTUP+'ERROR: authentication failed\n')) as call:
                with self.assertRaisesRegex(ValueError,'unexpected stderr error'):
                    usage.shared_agy_usage(root,cfg=cfg)
                self.assertEqual(call.call_count,1)

    def test_app_server_diagnostics_and_stderr_backpressure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'server.py'; cmd=[sys.executable,str(path)]
            fd_before=len(os.listdir('/proc/self/fd'))
            path.write_text("import sys; sys.stdin.readline(); sys.stderr.write('x'*300000+' authentication failed\\n'); sys.stderr.flush(); sys.exit(7)")
            with self.assertRaisesRegex(ValueError,r'initialize: EOF before response.*authentication failed') as exc:
                usage.codex_limits(cmd,timeout=15)
            self.assertLess(len(str(exc.exception)),250)
            path.write_text("import sys; sys.stdin.readline(); print('not-json',flush=True)")
            with self.assertRaisesRegex(ValueError,'invalid JSON'): usage.codex_limits(cmd,timeout=10)
            path.write_text("import sys; sys.stdin.readline(); print('{\"id\":1,\"error\":{\"code\":-32601,\"message\":\"private\"}}',flush=True)")
            with self.assertRaisesRegex(ValueError,'JSON-RPC error code=-32601') as exc:
                usage.codex_limits(cmd,timeout=10)
            self.assertNotIn('private',str(exc.exception))
            path.write_text("import sys; sys.stdin.readline(); print('x'*1100000,flush=True)")
            with self.assertRaisesRegex(ValueError,'frame too large'): usage.codex_limits(cmd,timeout=15)
            path.write_text('import time; time.sleep(30)')
            with self.assertRaisesRegex(TimeoutError,'timeout'): usage.codex_limits(cmd,timeout=.2)
            self.assertEqual(len(os.listdir('/proc/self/fd')),fd_before)

if __name__ == '__main__': unittest.main()
