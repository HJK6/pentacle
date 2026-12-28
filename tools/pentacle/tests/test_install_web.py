"""Installation must stop before modifying an unrelated or edited checkout."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class InstallWeb(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="Web install ")
        self.addCleanup(tmp.cleanup)
        self.core = Path(tmp.name) / "pentacle"
        self.web = self.core.parent / "pentacle-web"
        self.installer = self.core / "bin/install-web"
        self.installer.parent.mkdir(parents=True)
        shutil.copy(Path(__file__).resolve().parents[3] / "bin/install-web", self.installer)
        self.pin = self.core / "releases/web.commit"
        self.pin.parent.mkdir()
        self.pin.write_text("a" * 40 + "\n")

    def refused(self, message, *args):
        result = subprocess.run([self.installer, *args], cwd=self.core.parent,
                                env={"HOME": str(self.core.parent), "PATH": os.environ["PATH"],
                                     "GIT_ALLOW_PROTOCOL": "file"},
                                text=True, capture_output=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)

    def test_invalid_revision(self):
        for value in ("main\n", "a" * 40, "a" * 40 + "\n\n"):
            self.pin.write_text(value)
            self.refused("Invalid Web revision")
            self.assertFalse(self.web.exists())

    def test_existing_path_and_local_changes(self):
        self.web.mkdir()
        keep = self.web / "my file"
        keep.write_text("unchanged")
        self.refused("unused")
        self.refused("existing Pentacle Web checkout", "--update")
        subprocess.run(["git", "init", "-q", self.web], check=True)
        subprocess.run(["git", "-C", self.web, "remote", "add", "origin",
                        "https://github.com/HJK6/pentacle-web.git"], check=True)
        self.refused("Save your changes", "--update")
        self.assertEqual(keep.read_text(), "unchanged")
