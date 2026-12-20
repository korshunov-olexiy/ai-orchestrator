import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.engine import load_config
from orchestrator.tui import control,settings
from orchestrator.tui.actions import ACTIONS,dispatch
from orchestrator.tui.services import Workspace
from orchestrator.tui.workspace import write_state
from orchestrator.tui.app import Center
from orchestrator.tui.form import Preview


class Administration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        repo=root/'git'
        subprocess.run(['git','init','-q',str(repo)],check=True)
        self.path=root/'config.json'
        cfg=load_config(root)
        cfg['agents']['agy']['env']={'EXAMPLE':'private-canary'}
        cfg['extension']={'future':10}
        self.path.write_text(json.dumps(cfg))
        self.ctx=Workspace(root,repo,load_config(root),80)
        self.v={'key':'usage.refresh_seconds','value':'222','reset':False}

    def test_secret_and_backup(self):
        self.assertNotIn('private-canary',str(settings.listing(self.ctx)))
        before=self.path.read_bytes()
        view=settings.edit(self.ctx,self.v)
        self.assertEqual(self.path.read_bytes(),before)
        settings.edit(self.ctx,self.v|{'revision':view.revision})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode),0o600)
        self.assertEqual(load_config(self.ctx.root)['usage']['refresh_seconds'],222)
        self.assertEqual(load_config(self.ctx.root)['extension'],{'future':10})
        self.assertIn('private-canary',self.path.read_text())
        backup=next((self.ctx.root/'backups').iterdir())
        self.assertEqual(backup.read_bytes(),before)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode),0o600)

    def test_concurrent_and_invalid(self):
        before=self.path.read_bytes()
        for change in [{'value':'1'},{'value':'true'},{'key':'agents.agy.env'}]:
            with self.assertRaises(ValueError):
                settings.edit(self.ctx,self.v|change)
        preview=settings.edit(self.ctx,self.v)
        with self.assertRaises(ValueError):
            settings.edit(self.ctx,self.v|{'value':'225','revision':preview.revision})
        self.path.write_bytes(before+b' ')
        with self.assertRaises(ValueError):
            settings.edit(self.ctx,self.v|{'revision':preview.revision})
        self.assertEqual(self.path.read_bytes(),before+b' ')

    def test_memory_and_consent(self):
        with self.assertRaises(ValueError):
            dispatch(ACTIONS['memory_delete'],self.ctx,{'value':'1'},False)
        control.notes(self.ctx,dict(value='decision',text='запис приклад'),op='add')
        self.assertTrue(control.notes(self.ctx,{'query':'приклад'},op='search').lines)
        self.assertEqual(len(control.notes(self.ctx,op='list').lines),1)
        control.notes(self.ctx,dict(value='1'),op='archive')
        self.assertFalse(control.notes(self.ctx,op='list').lines)
        with patch.object(control.mcp,'setup') as setup:
            with self.assertRaises(ValueError):
                dispatch(ACTIONS['registration'],self.ctx,dict(action='setup',owner=''),False)
            setup.assert_not_called()

    def test_workflow_and_scope(self):
        with write_state(self.ctx) as (s,p):
            wid=control.workflow.create(s,p['id'],'review','review')
        self.assertTrue(control.workflows(self.ctx).lines)
        self.assertTrue(control.workflows(self.ctx,dict(workflow=wid,action='pause',ack='')).lines)
        with self.assertRaises(ValueError):
            control.workflows(self.ctx,dict(workflow=wid+1,action='cancel',ack=''))
        with self.assertRaises(ValueError):
            control.evidence(self.ctx,dict(run=44,action='list'))

    async def test_apply(self):
        app=Center(self.ctx.root,self.ctx.cfg)
        app.path=self.ctx.path
        async with app.run_test(size=(80,24)) as pilot:
            await app.workers.wait_for_complete()
            app.open_action('advanced',values=self.v)
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertIsInstance(app.screen,Preview)
            await pilot.click('#apply')
            await app.workers.wait_for_complete()
            self.assertEqual(app.cfg['usage']['refresh_seconds'],222)

    def test_safe_bridge(self):
        self.ctx.cfg['full_access']=False
        with patch.object(control.mcp,'setup') as setup, self.assertRaises(ValueError):
            control.bridge(self.ctx,{'action':'setup'})
        setup.assert_not_called()

    def test_workflow_unknown(self):
        with write_state(self.ctx) as (state,p):
            wid=control.workflow.create(state,p['id'],'review','task')
            state.write("update workflows set state='uncertain' where id=?",(wid,))
        with self.assertRaises(ValueError):
            control.workflows(self.ctx,dict(workflow=wid,action='resume',ack=''))
        with write_state(self.ctx) as (state,p):
            self.assertEqual(state.one('select state from workflows where id=?',(wid,))[0],'uncertain')
            self.assertFalse(state.one('select 1 from runs'))

    def test_reset_and_restore(self):
        preview=settings.edit(self.ctx,self.v)
        settings.edit(self.ctx,self.v|{'revision':preview.revision})
        reset=self.v|{'reset':True}
        settings.edit(self.ctx,reset|{'revision':settings.edit(self.ctx,reset).revision})
        self.assertEqual(load_config(self.ctx.root)['usage']['refresh_seconds'],180)

    def test_health_and_listing(self):
        self.assertIn('private-canary',self.path.read_text())
        for key in ('notes','stats','projects','settings','workflows','installation','bridge',
                    'status','tasks','quota','help','conversations','failover','queue','jobs'):
            view=dispatch(ACTIONS[key],self.ctx,{},False)
            self.assertNotIn('private-canary',str(view))
        self.assertEqual({a.category for a in ACTIONS.values()},
                         {'Діалог','Завдання','Сесії','Агенти','Workflow','Пам’ять','Проєкти','Налаштування','Система'})
