"""Ізольоване відтворення failover без доступу до моделей."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


if __name__=='__main__':
    base=Path(__file__).resolve().parents[1]
    tests=['test_orchestrator.IntegrationTests.test_'+name for name in
        ('failover_partial','native_quota_handoff','both_quota_then_resume','model_route_measured','model_route_retry')]
    tests+=['test_v040.SetupTests.test_real_bridge_during_failover','test_assurance',
            'test_rc5','test_budget','test_roles.Roles.test_handoff','test_v050.RuntimeTests.test_incomplete_tool_blocks_switch',
            'test_integrity.Integrity.test_expired_group_fallback']
    with tempfile.TemporaryDirectory() as home:
        env={k:v for k,v in os.environ.items() if k in ('PATH','LANG','TMPDIR','LD_PRELOAD','PREFIX','LD_LIBRARY_PATH','ANDROID_ROOT','ANDROID_DATA','TZ')}
        env.update(HOME=home,PYTHONPATH=str(base/'tests'),PYTHONDONTWRITEBYTECODE='1')
        print('integration_mock · локальний MCP · природна квота не перевіряється',flush=True)
        sys.exit(subprocess.call([sys.executable,'-B','-m','unittest','-v',*tests],cwd=base,env=env))
