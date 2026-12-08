"""heavy's seed marker (.heavy-seed.json): a gate snapshot names the work tree and commit it came from. heavy uses
only a marker it signed for this folder (any provider that seeds from a marker relies on this)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router"))
import git_seed_common  # noqa: E402
import heavy  # noqa: E402
import system_config

ORIGIN = "https://example.invalid/acme/app.git"


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                           "-c", "init.defaultBranch=main", "-C", cwd] + list(args),
                          check=True, capture_output=True).stdout.decode().strip()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as stream:
        stream.write(text)



class SeedMarker(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="seed-marker-test-")
        self.folder = os.path.realpath(self.folder)
        state = patch.dict(os.environ, {"HEAVY_STATE_DIR": os.path.join(self.folder, "state")})
        state.start()
        self.addCleanup(state.stop)
        policy = patch.dict(git_seed_common.UNSIGNED_POLICY, mode="refuse")     # a run of heavy main may have set it
        policy.start()
        self.addCleanup(policy.stop)
        self.wt = os.path.join(self.folder, "app")
        os.makedirs(self.wt)
        git(self.wt, "init", "-q")
        git(self.wt, "remote", "add", "origin", ORIGIN)
        for name in ("a.txt", "b.txt", "c.txt", "keep.txt", "sub/d.txt"):
            write(os.path.join(self.wt, name), "old " + name + "\n")
        git(self.wt, "add", "-A"); git(self.wt, "commit", "-qm", "one")
        self.first = git(self.wt, "rev-parse", "HEAD")
        write(os.path.join(self.wt, "keep.txt"), "second keep\n")
        git(self.wt, "add", "-A"); git(self.wt, "commit", "-qm", "two")
        self.commit = git(self.wt, "rev-parse", "HEAD")
        # the land tool keeps gate snapshots in its own state folder, which is another Git repo
        land = os.path.join(self.folder, "land")
        os.makedirs(land)
        git(land, "init", "-q"); git(land, "remote", "add", "origin", "https://example.invalid/acme/land.git")
        write(os.path.join(land, "state.txt"), "land\n")
        git(land, "add", "-A"); git(land, "commit", "-qm", "land")
        # snapshot of commit two: 2 changed files, 1 deleted file, the marker (untracked)
        self.snap = os.path.join(land, "gate-snapshot-x", "tree")
        for name in ("a.txt", "b.txt", "c.txt", "keep.txt", "sub/d.txt"):
            write(os.path.join(self.snap, name), git(self.wt, "show", "%s:%s" % (self.commit, name)) + "\n")
        write(os.path.join(self.snap, "a.txt"), "new a\n")
        write(os.path.join(self.snap, "b.txt"), "new b\n")
        os.unlink(os.path.join(self.snap, "c.txt"))
        self.set_marker({"worktree": self.wt, "commit": self.commit})
        # the work tree moves on after the snapshot: the marker's commit, not HEAD, must be used
        write(os.path.join(self.wt, "later.txt"), "later\n")
        git(self.wt, "add", "-A"); git(self.wt, "commit", "-qm", "three")

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def set_marker(self, value, signed=True):
        """A marker heavy wrote (signed for this folder) when the value allows one, else the raw value."""
        if signed and isinstance(value, dict):
            try:
                git_seed_common.write_seed_marker(self.snap, value["worktree"], value.get("commit"))
                return
            except ValueError:
                pass
        write(os.path.join(self.snap, ".heavy-seed.json"), json.dumps(value))

    def test_unsigned_markers_are_used_only_when_the_config_opts_into_commit(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        unsigned = {"worktree": self.wt, "commit": self.commit}
        self.set_marker(unsigned, signed=False)
        cases = [({}, None), ({"sync": None}, None), ({"sync": {"seed_marker_unsigned": "off"}}, None),
                 ({"sync": {"seed_marker_unsigned": "Commit"}}, None),
                 ({"sync": {"seed_marker_unsigned": "commit"}}, unsigned)]
        cases.append((system_config.read_routing(os.path.join(repo, "config", "routing.example.json")), None))
        for cfg, expected in cases:
            with self.subTest(sync=(cfg.get("sync") or {}).get("seed_marker_unsigned")):
                heavy.refresh_seed_marker_policy(cfg)
                self.assertEqual(heavy.seed_marker(self.snap), expected)
                self.assertEqual(git_seed_common.marker_unsigned_problem(self.snap) is None, expected is not None)
        heavy.refresh_seed_marker_policy({})
        self.assertIn("not signed by heavy", git_seed_common.marker_unsigned_problem(self.snap))


    def test_only_markers_heavy_wrote_for_this_folder_are_used(self):
        unsigned = {"worktree": self.wt, "commit": self.commit}
        self.set_marker(unsigned, signed=False)
        self.assertIsNone(heavy.seed_marker(self.snap))
        self.assertIn("not signed by heavy", git_seed_common.marker_unsigned_problem(self.snap))
        with patch.dict(git_seed_common.UNSIGNED_POLICY, mode="commit"):
            self.assertEqual(heavy.seed_marker(self.snap), unsigned)          # the transition rule: a commit it has
            self.set_marker({"worktree": self.wt, "commit": "1" * 40}, signed=False)
            self.assertIsNone(heavy.seed_marker(self.snap))
            self.set_marker({"worktree": self.wt}, signed=False)
            self.assertIsNone(heavy.seed_marker(self.snap))
        self.set_marker(unsigned)
        self.assertEqual(heavy.seed_marker(self.snap), unsigned)
        other = os.path.join(self.folder, "copied")                 # a signed marker copied into another folder
        os.makedirs(other)
        shutil.copy(os.path.join(self.snap, ".heavy-seed.json"), other)
        self.assertIsNone(heavy.seed_marker(other))
        with open(os.path.join(self.snap, ".heavy-seed.json")) as stream:
            forged = dict(json.load(stream), commit="0" * 40)
        write(os.path.join(self.snap, ".heavy-seed.json"), json.dumps(forged))
        self.assertIsNone(heavy.seed_marker(self.snap))
        key = os.path.join(self.folder, "state", "seed-marker.key")
        self.assertEqual(os.stat(key).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
