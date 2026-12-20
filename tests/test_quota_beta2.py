import unittest
from types import SimpleNamespace
from dataclasses import asdict
from orchestrator.quota_view import summary, stamp
from orchestrator.usage import UsageSnapshot
from orchestrator.intelligent import task_profile

class QuotaViewTests(unittest.TestCase):
    def render(self, values=(100,0), *, age=0, attempt='ok', quality='reported', width=32, blocked=()):
        rows=[asdict(UsageSnapshot('codex','Codex',w,v,2000,1000-age,1100-age,'fixture',quality if v is not None else 'disabled')) for w,v in zip(('5h','weekly'),values)]
        meter=SimpleNamespace(cfg={'agents':{'codex':{'command':['codex']}}},options={'enabled':True},cached=lambda _: {'rows':rows,'last_attempt_status':attempt,'last_success_at':1000-age})
        state=SimpleNamespace(all=lambda *a:blocked)
        return '\n'.join(summary(meter,state,('codex',),now=1000,width=width,ascii_only=False))
    def test_exhausted_and_date(self):
        text=self.render(); self.assertIn('100%',text); self.assertIn('0%',text); self.assertIn('Ліміт вичерпано',text); self.assertIn(stamp(2000),text); self.assertIn('░',text)
    def test_stale_not_available(self):
        text=self.render(age=200); self.assertIn('Дані застарілі',text); self.assertNotIn('Ліміт вичерпано',text)
    def test_disabled_and_failed(self):
        self.assertIn('вимкнено',self.render((None,95))); self.assertIn('Доступність не підтверджена',self.render((100,95),attempt='error'))
    def test_rounded_zero_and_cooldown(self):
        self.assertNotIn('Ліміт вичерпано',self.render(quality='rounded')); self.assertIn('Локальна пауза',self.render((100,95),blocked=[{'agent':'codex','blocked_until':2000}]))
    def test_small_nonzero(self):
        self.assertIn('<0.01%',self.render((0.001,99.999))); self.assertIn('<100%',self.render((0.001,99.999)))
    def test_task_profile(self):
        self.assertEqual(task_profile('Implement search')['kind'],'implementation'); self.assertEqual(task_profile('Виправ помилку')['kind'],'debug'); self.assertEqual(task_profile('hello')['kind'],'unknown'); self.assertEqual(task_profile('Implement tests')['kind'],'mixed')
