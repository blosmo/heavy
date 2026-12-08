"""Job-host copy paths: a git-seed removal never follows a link out of the copy, and a --pull path holds only what
this run made."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
from remote import cr_remote


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                           "-C", cwd] + list(args), check=True, capture_output=True).stdout.decode().strip()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as stream:
        stream.write(text)


class JobHostCopy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = os.path.realpath(tmp.name)
        os.makedirs(os.path.join(self.base, "results"))
        for name, value in (("BASE", self.base), ("copy_has_process", lambda *a, **k: False),
                            ("process_copy_paths", lambda *a, **k: [])):
            patch = mock.patch.object(cr_remote, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_a_seed_removal_does_not_follow_a_link_out_of_the_copy(self):
        source = os.path.join(self.base, "caller")
        os.makedirs(source)
        git(source, "init", "-q")
        write(os.path.join(source, "keep.txt"), "k\n")
        git(source, "add", ".")
        git(source, "commit", "-qm", "c")
        sha = git(source, "rev-parse", "HEAD")
        mirror = cr_remote.git_seed_mirror_path("owner__repo")
        os.makedirs(os.path.dirname(mirror))
        git(self.base, "clone", "-q", "--bare", source, mirror)
        victim = os.path.join(self.base, "wt", "other-copy", "f")
        write(victim, "another copy's file")
        copy = os.path.join(self.base, "wt", "copy1")
        os.makedirs(copy)
        os.symlink(os.path.dirname(victim), os.path.join(copy, "sub"))
        write(os.path.join(copy, "gone.txt"), "deleted by the caller")
        request = dict(action="checkout", key="owner__repo", sha=sha, wt_name="copy1", remove=["sub/f", "gone.txt"], deleted=[],
                       paths=None, job="job-1", lock_wait_s=5, copy_policy_protocol=1, commit_git=False)
        out = io.StringIO()
        with mock.patch.object(cr_remote.sys, "stdin", io.StringIO(json.dumps(request))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cr_remote.cmd_git_seed()
        reply = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual((reply["status"], reply["removed"]), ("ok", 1))
        self.assertTrue(os.path.exists(victim))
        self.assertFalse(os.path.lexists(os.path.join(copy, "gone.txt")))

    def test_a_pulled_folder_holds_only_what_this_run_makes(self):
        copy = os.path.join(self.base, "wt", "copy1")
        files = [".gitignore", "src/app.js", "dist/tracked.js"]
        for rel in files:
            write(os.path.join(copy, rel), "dist/\n" if rel == ".gitignore" else "caller " + rel)
        write(os.path.join(copy, ".heavy", "manifest"), json.dumps({"files": files}))
        write(os.path.join(copy, "dist", "old-bundle.js"), "built by an earlier job")
        write(os.path.join(copy, "dist", "deep", "old.map"), "built by an earlier job")
        write(os.path.join(copy, "notes.txt"), "left by an earlier job outside every pull")
        header = {"job_id": "job-2", "wt_name": "copy1", "proof_pulls": ["dist"], "copy_hygiene": {"mode": "off"}}
        with contextlib.redirect_stderr(io.StringIO()):
            cr_remote.copy_hygiene(copy, header)
        self.assertFalse(os.path.lexists(os.path.join(copy, "dist", "old-bundle.js")))
        self.assertFalse(os.path.lexists(os.path.join(copy, "dist", "deep")))
        for rel in files + ["notes.txt"]:
            self.assertTrue(os.path.exists(os.path.join(copy, rel)), rel)


if __name__ == "__main__":
    unittest.main()
