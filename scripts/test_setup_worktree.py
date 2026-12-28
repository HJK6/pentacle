"""Local controls for the opt-in developer setup. No package downloads."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import setup_worktree as setup
else:
    import setup_worktree as setup


class SetupTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.seed = self.root / "seed"
        self.seed.mkdir()
        self.file = self.seed / "library"
        self.file.write_text("source")

    def test_content_and_mode_are_both_verified(self):
        before = setup.digest(self.seed)
        self.file.chmod(0o700)
        self.assertNotEqual(before, setup.digest(self.seed))
        before = setup.digest(self.seed)
        self.file.write_text("edited")
        self.assertNotEqual(before, setup.digest(self.seed))

    def test_relative_project_link_is_local_but_other_escapes_fail(self):
        alias = self.seed / "chat-core"
        alias.symlink_to("../pentacle-chat-core")
        setup.digest(self.seed)
        alias.unlink()
        for destination in ("../other", "/tmp", "../../pentacle-chat-core"):
            alias.symlink_to(destination)
            with self.assertRaises(ValueError):
                setup.digest(self.seed)
            alias.unlink()

    def test_existing_paths_and_dangling_links_remain_untouched(self):
        for name in ("node_modules", ".venv"):
            target = self.root / name
            target.symlink_to("absent")
            with self.assertRaises(FileExistsError):
                setup.require_empty(self.root)
            self.assertEqual(os.readlink(target), "absent")
            target.unlink()
            target.mkdir()
            with self.assertRaises(FileExistsError):
                setup.require_empty(self.root)
            target.rmdir()

    def test_cache_corruption_never_reaches_checkout(self):
        key = setup.digest(self.seed)
        self.file.write_text("tampered")
        with ExitStack() as rollback, patch.object(setup, "run") as run:
            with self.assertRaises(ValueError):
                setup.clone(self.seed, self.root / "target", key, rollback)
            run.assert_not_called()
        self.assertFalse((self.root / "target").exists())

    def test_failed_copy_leaves_no_partial_install(self):
        target = self.root / "target"
        with patch.object(setup, "run", side_effect=OSError("copy failed")):
            with self.assertRaises(OSError), ExitStack() as rollback:
                setup.clone(self.seed, target, setup.digest(self.seed), rollback)
        self.assertFalse(target.exists())
        self.assertEqual(self.file.read_text(), "source")

    def test_rollback_leaves_a_replacement_alone(self):
        target = self.root / ".venv"
        with ExitStack() as rollback:
            setup.reserve(target, rollback)
            target.rename(self.root / "original")
            target.mkdir()
        self.assertTrue(target.is_dir())

    def test_service_failure_rolls_back_new_web_and_service_directories(self):
        def fake_node(root, cache, cleanup):
            setup.reserve(root / "node_modules", cleanup)

        with (patch.object(setup, "ROOT", self.root),
              patch.object(setup.Path, "home", return_value=self.root),
              patch.object(setup.shutil, "which", return_value="uv"),
              patch.object(setup, "prepare_node", side_effect=fake_node),
              patch.object(setup, "run", side_effect=OSError("venv failed")),
              self.assertRaisesRegex(OSError, "venv failed")):
            setup.main()
        setup.require_empty(self.root)

    @patch.object(setup.subprocess, "check_output", return_value="version")
    def test_each_input_is_required_and_invalidates_the_seed(self, _versions):
        with self.assertRaises(FileNotFoundError):
            setup.cache_key(self.root)
        for name in setup.NODE_INPUTS:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("initial")
        key = setup.cache_key(self.root)
        for name in setup.NODE_INPUTS:
            (self.root / name).write_text("changed")
            self.assertNotEqual(key, setup.cache_key(self.root))
            (self.root / name).write_text("initial")


if __name__ == "__main__":
    unittest.main()
