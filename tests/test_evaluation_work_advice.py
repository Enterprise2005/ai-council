import unittest
from core.agent_evaluation import work_recommendation, WORK_SAMPLES

class WorkAdviceTests(unittest.TestCase):
    def record(self, passed):
        return dict(status='completed', tasks=[dict(kind=kind, status='completed', score=int(kind in passed)) for kind in WORK_SAMPLES])
    def test_passed_samples_map_to_specific_work(self):
        text = work_recommendation(self.record(['testing', 'writing']))
        self.assertIn('测试用例初稿', text)
        self.assertIn('维护通知', text)
        self.assertIn('尚未证明：流程分析、基础代码', text)
        self.assertNotIn('可优先尝试：简单 Python', text)
    def test_stale_failed_and_cancelled_do_not_recommend(self):
        for change in [dict(stale=True), dict(status='failed'), dict(status='cancelled')]:
            text = work_recommendation({**self.record(WORK_SAMPLES), **change})
            self.assertNotIn('可优先尝试', text)
    def test_failed_task_boolean_score_and_missing_tasks_are_unproven(self):
        record = self.record([])
        record['tasks'][0].update(score=True)
        record['tasks'][1].update(score=1, status='failed')
        self.assertIn('暂无通过样本', work_recommendation(record))
        self.assertIn('暂无通过样本', work_recommendation(dict(status='completed')))
    def test_all_pass_still_limits_claims(self):
        text = work_recommendation(self.record(WORK_SAMPLES))
        self.assertIn('复杂规划', text)
        self.assertIn('未验证', text)
