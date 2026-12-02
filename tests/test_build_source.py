"""
test_build_source.py - the installer is built from the last commit, so a paths.py with your own
uncommitted defaults (E:\\Ripped, your library) never ends up in a build other people download.
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(shutil.which("git"), "needs git")
class CleanSource(unittest.TestCase):
    def test_builds_from_the_last_commit(self):
        repo = Path(tempfile.mkdtemp())
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
        git("init", "-q")
        (repo / "paths.py").write_text('APP_VERSION = "9.9.9"\nROOT = "default"\n')
        (repo / "app.py").write_text("x = 1\n")
        git("add", ".")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one")
        (repo / "paths.py").write_text('APP_VERSION = "9.9.9"\nROOT = "E:/Ripped"\n')  # personal, not committed
        sys.path.insert(0, str(ROOT))
        bi = importlib.import_module("build_installer")
        with mock.patch.object(bi, "HERE", repo), mock.patch.object(bi, "OUT", repo / "installer"), \
                mock.patch.object(sys, "argv", ["build_installer.py"]):
            src = bi.clean_source()
        self.assertEqual(src, repo / "installer" / "source")
        self.assertIn('"default"', (src / "paths.py").read_text())
        self.assertTrue((src / "app.py").exists())
        with mock.patch.object(bi, "HERE", repo), mock.patch.object(sys, "argv", ["b", "--from-folder"]):
            self.assertEqual(bi.clean_source(), repo)


if __name__ == "__main__":
    unittest.main()
