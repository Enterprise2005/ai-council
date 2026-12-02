import copy
import unittest
from core.plan_presentation import readable_proposal

class PlanPresentationTests(unittest.TestCase):
    def proposal(self):
        return dict(goal='做一个番茄钟', target='D:/example/timer', workflow='new_project', plan='RAW APPROVAL SOURCE', auto_plan=dict(
            planner='a', integrator='a', verifier='codex', max_workers=2,
            candidates=[dict(id='a', name='网页成员')], tasks=[dict(id='page', member_id='a', goal='实现网页',
            allowed_paths=['index.html'], depends_on=[], inputs='25分钟', reason='明确分工', acceptance=['暂停后保留时间'])],
            verification_commands=['python -B tests/check.py'], manual_checks=['窄屏尚未验证'], constraints=['不联网'],
            agent_bindings={'a':'internal-hash'}))
    def test_summary_explains_work_and_preserves_approval_data(self):
        proposal = self.proposal(); before = copy.deepcopy(proposal)
        text = readable_proposal(proposal)
        for expected in ['尚未创建', '做一个番茄钟', '网页成员', 'index.html', '暂停后保留时间', '窄屏尚未验证', '审阅并批准']:
            self.assertIn(expected, text)
        self.assertNotIn('internal-hash', text)
        self.assertNotIn('agent_bindings', text)
        self.assertEqual(proposal, before)
    def test_legacy_plan_retains_original_text(self):
        self.assertEqual(readable_proposal(dict(plan='legacy raw')), 'legacy raw')
