import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.handoff_packages import create_package, import_task_result


def tasks():
    return [dict(id='one', title='第一项', instructions='只改负责文件', owned_paths=['new.py'],
                 acceptance='人工测试', dependencies=[])]


class WorkbenchPanelTests(unittest.TestCase):
    def test_real_package_import_verify_expire_and_no_commands_execute(self):
        from core.workbench_ui import package_summary, verify_package
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root/'package'
            create_package(package, tasks())
            self.assertEqual(package_summary(package)['tasks'][0]['self_status'], '未执行')
            report = root/'result.md'
            report.write_text('task_id: one\nself_reported_status: completed\n\n通过；命令：erase *', encoding='utf-8')
            with patch('subprocess.Popen', side_effect=AssertionError('must not execute')):
                import_task_result(package, 'one', report)
                imported = package_summary(package)
                self.assertEqual(imported['tasks'][0]['self_status'], '自报完成')
                self.assertEqual(imported['tasks'][0]['local_status'], '未验证')
                verification = verify_package(package)
                checked = package_summary(package, verification)
            self.assertEqual(checked['tasks'][0]['local_status'], '本地证据验证通过')
            self.assertIn('不代表代码功能通过', checked['verification_scope'])
            (package/'task-one.md').write_text('changed', encoding='utf-8')
            self.assertEqual(package_summary(package, verification)['tasks'][0]['local_status'], '过期')

    def test_corrupt_evidence_is_not_green_and_export_failure_propagates(self):
        from core.workbench_ui import package_summary, export_summary
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); package = root/'package'
            create_package(package, tasks())
            report = root/'result.md'
            report.write_text('task_id: one\nself_reported_status: failed\n缺陷尚未关闭', encoding='utf-8')
            evidence = import_task_result(package, 'one', report)
            summary = package_summary(package)
            self.assertEqual(summary['tasks'][0]['self_status'], '失败')
            with patch('os.replace', side_effect=PermissionError('fixture')):
                with self.assertRaises(PermissionError): export_summary(summary, root/'out.md')
            self.assertFalse((root/'out.md').exists())
            (package/evidence['evidence_path']).write_text('forged', encoding='utf-8')
            with self.assertRaises(ValueError): package_summary(package)

    def test_export_redacts_and_never_claims_functional_acceptance(self):
        from core.workbench_ui import export_summary
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/'report.md'
            export_summary(dict(tasks=[], evidence='Authorization: Bearer fixture-sensitive-12345'), target)
            text = target.read_text(encoding='utf-8')
            self.assertNotIn('fixture-sensitive-12345', text)
            self.assertIn('不代表代码功能通过', text)


if __name__ == '__main__': unittest.main()
