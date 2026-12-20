"""Release/source boundary and manifest checks, without provider calls."""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from scripts.deploy import verify_source, source_version
from orchestrator import __version__

ROOT = Path(__file__).resolve().parents[1]

class ReleaseManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.files = {}
        for name in ('.gitignore','orchestrator/__init__.py','orchestrator/cli.py',
                     'config.example.json','install.sh','update.sh','scripts/deploy.py',
                     'README.md','LICENSE',
                     'docs/licenses/fixture.txt','tests/test_example.py'):
            path = self.root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = (ROOT/name).read_bytes() if name == 'orchestrator/__init__.py' else b'fixture\n'
            path.write_bytes(data)
            self.files[name] = hashlib.sha256(data).hexdigest()
        self.data = {'version': __version__, 'files':self.files}
        self.manifest = self.root/'MANIFEST.json'
        self.save()

    def save(self):
        self.manifest.write_text(json.dumps(self.data), encoding='utf-8')

    def test_valid_manifest_and_source_mode(self):
        self.assertEqual(source_version(self.root), __version__)
        self.assertTrue(verify_source(self.root, require_manifest=True))
        self.manifest.unlink()
        self.assertFalse(verify_source(self.root))
        with self.assertRaisesRegex(SystemExit, 'Відсутній MANIFEST'):
            verify_source(self.root, require_manifest=True)

    def test_modified_gitignore_rejected_until_developer_removes_manifest(self):
        (self.root/'.gitignore').write_text('new-ignore\n')
        with self.assertRaisesRegex(SystemExit, r'Пошкоджено файл релізу .gitignore'):
            verify_source(self.root)
        self.manifest.unlink()
        self.assertFalse(verify_source(self.root))

    def test_missing_manifest_entry_and_empty_inventory_rejected(self):
        del self.files['orchestrator/cli.py']
        self.save()
        with self.assertRaisesRegex(SystemExit, 'Incomplete'):
            verify_source(self.root)
        self.data['files'] = {}
        self.save()
        with self.assertRaisesRegex(SystemExit, 'Empty'):
            verify_source(self.root)

    def test_version_mismatch_and_duplicate_keys_rejected(self):
        self.data['version'] = '0.0.0'
        self.save()
        with self.assertRaisesRegex(SystemExit, 'version mismatch'):
            verify_source(self.root)
        self.manifest.write_text('{"version":"1","version":"2","files":{}}')
        with self.assertRaisesRegex(SystemExit, 'Duplicate'):
            verify_source(self.root)

    def test_unlisted_script_and_doc_rejected(self):
        for name in ('scripts/extra.py','EXTRA.md','tests/extra.py'):
            with self.subTest(name=name):
                p = self.root/name
                p.write_text('fixture')
                with self.assertRaisesRegex(SystemExit, 'Сторонній файл'):
                    verify_source(self.root)
                p.unlink()

    def test_parent_symlink_and_traversal_rejected(self):
        self.files['../outside'] = '0'*64
        self.save()
        with self.assertRaisesRegex(SystemExit, 'Пошкоджено файл'):
            verify_source(self.root)
        del self.files['../outside']
        self.save()
        old = self.root/'moved'
        (self.root/'docs').rename(old)
        (self.root/'docs').symlink_to(old, target_is_directory=True)
        with self.assertRaisesRegex(SystemExit, 'Пошкоджено файл'):
            verify_source(self.root)

    def test_build_mismatch_rejected(self):
        self.data['build'] = '0'*64
        self.save()
        with self.assertRaisesRegex(SystemExit, 'BUILD mismatch'):
            verify_source(self.root)

    def test_verify_only_missing_manifest_does_not_create_runtime(self):
        # Execute an isolated copy of deploy.py, not the real source tree.
        script = self.root/'scripts/deploy.py'
        script.write_bytes((ROOT/'scripts/deploy.py').read_bytes())
        self.manifest.unlink()
        home = self.root/'uncreated-runtime'
        bindir = self.root/'uncreated-bin'
        proc = subprocess.run([sys.executable, str(script), '--verify-only', '--home', str(home), '--bin-dir', str(bindir)],
                              capture_output=True, text=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('Відсутній MANIFEST', proc.stderr)
        self.assertFalse(home.exists())
        self.assertFalse(bindir.exists())

if __name__ == '__main__':
    unittest.main()
