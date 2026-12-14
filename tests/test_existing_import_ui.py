"""Fast Node UI checks for universal import of existing sideloaded apps."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), 'Node exercises StoreUI existing-import behavior')
class ExistingImportUI(unittest.TestCase):
    def test_behavior(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            ['node', '--test', str(root / 'tests/existing_import_ui.cjs')],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
