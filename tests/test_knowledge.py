from pathlib import Path
import subprocess
import tempfile
import unittest

from orchestrator.knowledge import refresh,search
from orchestrator.memory import manage,recall
from orchestrator.console import current_project
from orchestrator.state import State
from orchestrator.engine import context_prompt
from orchestrator.gitstate import snapshot


class Knowledge(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name)
        self.root=self.home/'repo'
        subprocess.run(['git','init','-q',self.root],check=True)
        self.db=State(self.home)
        self.addCleanup(self.db.close)
        current_project(self.db,self.root)
        self.path=self.root/'main.py'
        self.path.write_text('def rainbow():\n    return 5\n')

    def index(self):
        return refresh(self.db,1,self.root,{})

    def test_incremental(self):
        self.assertEqual(self.index()['updated'],1)
        self.assertEqual(self.index()['updated'],0)
        self.assertEqual(search(self.db,1,self.root,'rainbow',{},True)[0]['first_line'],1)
        self.assertFalse(search(self.db,2,self.root,'rainbow',{}))
        self.path.write_text('def sunbeam():\n    return 5\n')
        self.assertFalse(search(self.db,1,self.root,'rainbow',{}))
        self.assertEqual(self.index()['updated'],1)
        other=self.path.rename(self.root/'next.py')
        self.assertEqual(self.index(),dict(updated=1,removed=1))
        self.assertEqual(search(self.db,1,self.root,'sunbeam',{})[0]['path'],'next.py')
        other.unlink()
        self.assertEqual(self.index()['removed'],1)
        self.assertEqual(self.db.one('SELECT count(*) FROM code_fts')[0],0)

    def test_filter(self):
        for name in ('build/a.py','ignore.py','.env.json','private.pem','auth.json','.git/not.py','node_modules/foo.js'):
            path=self.root/name
            path.parent.mkdir(exist_ok=True)
            path.write_text('invisible')
        (self.root/'.gitignore').write_text('ignore.py\n')
        (self.root/'s.py').write_text('password=fixture123')
        (self.root/'link.py').symlink_to(self.path)
        self.assertEqual(self.index()['updated'],1)
        self.assertFalse(search(self.db,1,self.root,'invisible',{}))

    def test_context(self):
        self.index()
        t=self.db.create(1,'rainbow')
        task=self.db.task(t)
        ctx=context_prompt(self.db,task,snapshot(self.root),'codex',10000)
        self.assertIn('main.py L1-2',ctx)
        self.db.session(t,'codex','abc')
        self.db.write('UPDATE native_sessions SET synced=9999999999')
        self.assertNotIn('main.py L1-2',context_prompt(self.db,task,snapshot(self.root),'codex',10000,True))

    def test_management(self):
        key=manage(self.db,1,'add','dependency','sunbeam')
        self.assertEqual(recall(self.db,1,'sunbeam')[0]['kind'],'dependency')
        new=manage(self.db,1,'edit',key,'rainbow')
        self.assertFalse(recall(self.db,1,'sunbeam'))
        self.db.create(1,'private conversation')
        path=self.home/'private.jsonl'
        manage(self.db,1,'export',path)
        self.assertNotIn('conversation',path.read_text())
        self.assertEqual(manage(self.db,1,'import-trusted',path),1)
        manage(self.db,1,'delete',key)
        manage(self.db,1,'archive',new)
        self.assertEqual(manage(self.db,1,'stats')['dependency'],1)
        self.assertFalse(self.db.all('PRAGMA foreign_key_check'))
