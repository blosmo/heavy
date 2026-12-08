"""a snapshot folder (seed marker, no .git) inside another Git repo is the job's root."""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router"))
import heavy


class SnapshotRoot(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.repo = os.path.realpath(os.path.join(self.folder.name, "land"))
        self.tree = os.path.join(self.repo, "tmp", "gate-snapshot-x", "tree")
        os.makedirs(os.path.join(self.tree, "src", "deep"))
        os.makedirs(os.path.join(self.repo, "tmp", "plain", "sub"))
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        with open(os.path.join(self.tree, heavy.SEED_MARKER), "w") as stream:
            stream.write('{"worktree": "/nowhere"}')

    def tearDown(self):
        self.folder.cleanup()

    def test_snapshot_inside_a_repo_is_the_root(self):
        top = heavy.git_root(self.tree)
        self.assertEqual(os.path.realpath(top), self.repo)
        self.assertEqual(heavy.snapshot_root(self.tree, top), self.tree)
        self.assertEqual(heavy.snapshot_root(os.path.join(self.tree, "src", "deep"), top), self.tree)

    def test_folders_of_the_repo_itself_keep_the_repo_root(self):
        top = heavy.git_root(self.repo)
        self.assertIsNone(heavy.snapshot_root(self.repo, top))
        self.assertIsNone(heavy.snapshot_root(os.path.join(self.repo, "tmp", "plain", "sub"), top))
        self.assertIsNone(heavy.snapshot_root(os.path.join(self.repo, "tmp"), top))

    def test_a_marker_at_the_repo_top_or_beside_a_git_folder_is_not_a_snapshot(self):
        with open(os.path.join(self.repo, heavy.SEED_MARKER), "w") as stream:
            stream.write("{}")
        self.assertIsNone(heavy.snapshot_root(self.repo, heavy.git_root(self.repo)))
        inner = os.path.join(self.repo, "tmp", "inner")
        os.makedirs(inner)
        subprocess.run(["git", "init", "-q", inner], check=True)
        with open(os.path.join(inner, heavy.SEED_MARKER), "w") as stream:
            stream.write("{}")
        self.assertIsNone(heavy.snapshot_root(inner, heavy.git_root(inner)))

    def test_no_repo_gives_none(self):
        self.assertIsNone(heavy.snapshot_root(self.tree, None))
        self.assertIsNone(heavy.snapshot_root("/", "/does/not/exist"))


if __name__ == "__main__":
    unittest.main()
