"""Extracted modules and source-specific packaging stay independent of app startup."""
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build_installer
import build_linux
import drive_locks
import filing_io


class ModuleBoundaries(unittest.TestCase):
    def test_implementations_import_without_coordinators_or_workers(self):
        with tempfile.TemporaryDirectory() as temp:
            subprocess.run([sys.executable, '-c', '''
import importlib, os, sys
from unittest.mock import patch
os.environ['SHELFRIP_DATA'] = sys.argv[1]
with patch('threading.Thread.start', side_effect=AssertionError('worker started')):
    for name in ('tmdb', 'library_index', 'makemkv', 'drive_locks', 'subtitle_decode',
                 'flac', 'music_metadata', 'windows_picker', 'filing_io'):
        importlib.import_module(name)
assert not set(('app', 'identify', 'rip_all', 'review', 'music', 'subcheck', 'desktop')) & sys.modules.keys()
''', temp], cwd=ROOT, check=True)

    def test_drive_check_uses_supplied_live_status(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = {'output_root': temp}
            drive = {'device': r'\Device\CdRom1', 'disc_label': 'DISC'}
            status = {'D:': {'label': 'DISC'}}
            self.assertTrue(drive_locks.same_disc_elsewhere(cfg, drive, {'D:'}, status))
            status['D:']['label'] = 'OTHER'
            self.assertFalse(drive_locks.same_disc_elsewhere(cfg, drive, {'D:'}, status))
            self.assertFalse(drive_locks.same_disc_elsewhere(cfg, drive, {'D:'}, {}))

    def test_failed_transfer_verification_preserves_original(self):
        with tempfile.TemporaryDirectory() as temp:
            src, dst = Path(temp) / 'source.mkv', Path(temp) / 'library' / 'movie.mkv'
            src.write_bytes(b'media')
            with self.assertRaisesRegex(IOError, 'original was kept'):
                filing_io.copy_with_progress(src, dst, {'done_bytes': 0}, beat=lambda job: None,
                    stopped=InterruptedError, verify=lambda a, b: 'wrong duration',
                    same_device=lambda a, b: False)
            self.assertEqual(src.read_bytes(), b'media')
            self.assertFalse(dst.exists())
            self.assertFalse(dst.with_name(dst.name + '.partial').exists())

    def source(self, root):
        source = root / 'source'
        source.mkdir()
        (source / 'paths.py').write_text('APP_VERSION = "9.9.9"\n')
        (source / 'fixture.py').write_text('VALUE = 1\n')
        (source / 'runtime_modules.json').write_text(json.dumps(['paths', 'fixture']))
        return source

    def test_linux_build_uses_manifest_in_selected_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = build_linux.build(self.source(root), root / 'output')
            with tarfile.open(archive) as package:
                names = set(package.getnames())
            self.assertIn('shelfrip/fixture.py', names)
            self.assertIn('shelfrip/runtime_modules.json', names)
            self.assertNotIn('shelfrip/app.py', names)

    def test_windows_build_uses_manifest_in_exported_source(self):
        class CapturedCommand(Exception):
            pass
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self.source(root)
            (source / 'icon.ico').touch()
            with patch.object(build_installer, 'HERE', source), \
                 patch.object(build_installer, 'OUT', root / 'output'), \
                 patch.object(build_installer, 'clean_source', return_value=source), \
                 patch.object(build_installer, 'run', side_effect=CapturedCommand) as run, \
                 patch.object(sys, 'argv', ['build_installer.py', '--skip-pip']):
                with self.assertRaises(CapturedCommand):
                    build_installer.main()
            cmd = run.call_args.args[0]
            hidden = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--hidden-import']
            self.assertEqual(hidden, ['paths', 'fixture'])


if __name__ == '__main__':
    unittest.main()
