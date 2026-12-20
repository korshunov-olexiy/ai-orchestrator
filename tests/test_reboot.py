import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import reboot
from orchestrator.state import State


class Reboot(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        db=State(root)
        self.addCleanup(db.close)
        self.db=db
        db.write("INSERT INTO projects(name,path) VALUES('test',?)",(str(root),))
        db.create(1,'probe')
        db.task_status(1,'running')
        db.task_status(1,'interrupted')
        db.write("INSERT INTO workflows(project_id,mode,state) VALUES(1,'verify','interrupted')")
        db.write("INSERT INTO steps(workflow,task,role,state,attempts) VALUES(1,1,'verify','interrupted',1)")
        db.checkpoint(1,None,'before',{})
        db.write("""INSERT INTO jobs(id,project_id,task_id,pid,identity,state,exit_code,started,finished)
                    VALUES('job',1,1,100,'old','cancelled',-15,1,2)""")
        self.data=dict(boot='previous',task=1,version=reboot.__version__,build=reboot.provenance.BUILD,home=str(root),project=1,workflow=1,job=['job',100,'old'])
        for obj,key,value in [(reboot,'ROOT',root),(reboot,'boot',lambda:'current'),
                              (reboot,'identity',lambda pid:''),(reboot.mcp,'port_busy',lambda:False),
                              (reboot.runtime,'start',lambda state,pid:None)]:
            patcher=patch.object(obj,key,value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_recorded_shutdown(self):
        reboot.verify(self.data)

    def test_lost_result(self):
        self.db.write("UPDATE jobs SET state='uncertain',exit_code=NULL,finished=NULL")
        reboot.verify(self.data)

    def test_invalid_evidence(self):
        for state,code,end in [('completed',0,2),('cancelled',0,2),('cancelled',None,2),
                               ('cancelled',-15,None),('uncertain',0,None),('timeout',-15,2)]:
            with self.subTest(state=state,code=code,end=end):
                self.db.write('UPDATE jobs SET state=?,exit_code=?,finished=?',(state,code,end))
                with self.assertRaisesRegex(RuntimeError,'job'):
                    reboot.verify(self.data)

    def test_duplicate(self):
        self.db.write("INSERT INTO jobs(id,project_id,task_id,state) VALUES('again',1,1,'uncertain')")
        with self.assertRaisesRegex(RuntimeError,'job'):
            reboot.verify(self.data)
