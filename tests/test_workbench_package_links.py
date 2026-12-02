import os
import tempfile
import unittest
from pathlib import Path

from core.handoff_packages import create_package, load_package
from core.workbench_ui import package_summary, verify_package


class WorkbenchPackageLinkTests(unittest.TestCase):
    def test_workbench_preserves_package_link_rejection(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / 'package'
            create_package(package, [dict(id='one', title='local', instructions='local',
                owned_paths=['a.txt'], acceptance='local', dependencies=[])])
            link = root / 'linked'
            if os.name == 'nt':
                import _winapi
                _winapi.CreateJunction(str(package), str(link))
            else:
                link.symlink_to(package, target_is_directory=True)
            for path in (link, link / 'manifest.json'):
                for reader in (load_package, verify_package, package_summary):
                    with self.subTest(path=path.name, reader=reader.__name__), self.assertRaises(ValueError):
                        reader(path)
            self.assertEqual(package_summary(package / 'manifest.json')['tasks'][0]['id'], 'one')
            self.assertIn('digest', verify_package(package / 'manifest.json'))
