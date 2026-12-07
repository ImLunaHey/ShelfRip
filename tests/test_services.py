"""Service isolation and packaged application imports."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import discs
TMP = discs.setup_env({})
import rip_progress
import library_reports
import build_linux
import rip_all

ROOT = Path(__file__).resolve().parent.parent


class AppServices(unittest.TestCase):
    def test_import_services_without_http_app_or_workers(self):
        subprocess.run([sys.executable, '-c', '''
import importlib, sys
from unittest.mock import patch
with patch('threading.Thread.start', side_effect=AssertionError('worker started')):
    for name in ('settings', 'notifications', 'disc_lookup', 'setup_checks', 'rip_progress',
                 'library_reports', 'ripper', 'desktop_lifecycle', 'updates', 'diagnostics'):
        importlib.import_module(name)
assert 'app' not in sys.modules
assert 'review' not in sys.modules
'''], cwd=ROOT, check=True)

    def test_progress_instances_keep_independent_cached_totals(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            filed = root / '_Filed' / 'DISC' / 'plan.json'
            filed.parent.mkdir(parents=True)
            filed.write_text(json.dumps({'status': 'filed', 'kind': 'tv', 'items': [
                {'action': 'move', 'duration_seconds': 3600}]}))
            (root / rip_all.DAMAGED).write_text(json.dumps([{'label': 'Damaged disc'}]))
            cfg = {'output_root': str(root), 'plex_library_root': str(root)}
            first, second = rip_progress.ProgressService(), rip_progress.ProgressService()
            result = first.job_stats(cfg, 2, 1)
            self.assertEqual((result['tv'], result['hours'], result['waiting'], result['ripping']), (1, 1, 2, 1))
            self.assertEqual(result['damaged'], [{'label': 'Damaged disc'}])
            filed.unlink()
            self.assertEqual(first.job_stats(cfg, 0, 0)['discs'], 1)
            self.assertEqual(second.job_stats(cfg, 0, 0)['discs'], 0)

    def test_report_uses_supplied_library_and_keeps_snapshot_identity(self):
        report, other = library_reports.LibraryReport(), library_reports.LibraryReport()
        snapshot = report.state
        library = Mock(return_value={'movies': [], 'shows': []})
        report.build(library=library, cfg={'media_server': 'jellyfin'}, tmdb=None)
        library.assert_called_once_with(refresh=True)
        self.assertIs(report.state, snapshot)
        self.assertEqual(snapshot['state'], 'done')
        self.assertEqual(snapshot['counts'], {'movies': 0, 'shows': 0})
        self.assertEqual(snapshot['plex'], {'unsupported': True, 'server_name': 'Jellyfin'})
        self.assertEqual(other.state, {'state': 'none'})
        report.build(library=Mock(side_effect=OSError('unavailable')), cfg={}, tmdb=None)
        self.assertIs(report.state, snapshot)
        self.assertEqual(snapshot, {'state': 'error', 'step': 'Reading the library folders', 'error': 'unavailable'})

    def test_linux_archive_imports_app_without_source_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            archive = build_linux.build(ROOT, output)
            with tarfile.open(archive) as package:
                try:
                    package.extractall(output / 'unpacked', filter='data')
                except TypeError:  # Python versions without extraction filters; our own archive.
                    package.extractall(output / 'unpacked')
            env = {**os.environ, 'SHELFRIP_DATA': str(output / 'data')}
            env.pop('PYTHONPATH', None)
            subprocess.run([sys.executable, '-c',
                            'import app; assert app.REPORT["state"] == "none"; assert app.RUNTIME.ripper is None'],
                           cwd=output / 'unpacked' / 'shelfrip', env=env, check=True)


if __name__ == '__main__':
    unittest.main()
