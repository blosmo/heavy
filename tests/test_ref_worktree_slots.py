"""`heavy --ref` work tree slots. When 20 workers of one project held all 16 slots
(each slot is held for the whole queue wait) and a job exited with "all 16 temporary work tree slots ... in use".

1. No free slot is a wait, never a refusal.
2. A slot held by a process that ended is free again (the flock dies with its process): no slot leaks.
3. The bound is the caller's free disk (worktree_slots.min_free_gb for a NEW slot folder), the count is worktree_slots.max_slots.
"""
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import cleanup
import heavy


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false"] + list(args), check=True, capture_output=True, text=True).stdout.strip()


class Slots(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="ref-slots-")
        self.addCleanup(scratch.cleanup)
        self.tmp = scratch.name
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q")
        with open(os.path.join(self.repo, "a.txt"), "w") as stream:
            stream.write("one\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "one")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        self.config = os.path.join(self.tmp, "routing.json")
        self.write_config(2, 0)
        for name, value in {"DATA": self.tmp, "WORKTREE_SLOT_DIR": os.path.join(self.tmp, "k5-trees"), "INSTALLED_CONFIG": self.config,
                            "WORKTREE_SLOT_WAIT_S": 0.05, "say": lambda msg: None}.items():
            mock.patch.object(heavy, name, value).start()
        heavy._REF_JOB.clear()
        heavy._REF_JOB["orig_cwd"] = os.getcwd()
        common = os.path.realpath(os.path.join(self.repo, ".git"))
        self.base = os.path.join(heavy.WORKTREE_SLOT_DIR, hashlib.sha1(common.encode()).hexdigest()[:12])
        os.makedirs(self.base)

    def tearDown(self):
        heavy.ref_release_checkout()
        heavy._REF_JOB.clear()
        mock.patch.stopall()

    def write_config(self, slots, floor):
        with open(self.config, "w") as stream:
            json.dump({"worktree_slots": {"max_slots": slots, "min_free_gb": floor}}, stream)

    def hold(self, slot):
        lock = open(os.path.join(self.base, "slot-%d.lock" % slot), "a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock

    def fake_cheap_worktree(self, refuse=False):
        root = Path(self.tmp, "cow")
        root.mkdir()
        script = Path(self.tmp, "cheap-worktree")
        script.write_text("#!" + sys.executable + "\n"
                          "import pathlib, shutil, sys\n"
                          "args = sys.argv[1:]\n"
                          f"if args == ['--where']: print({str(root)!r})\n"
                          "elif args[:2] == ['--remove', '--force']: shutil.rmtree(args[2])\n"
                          f"elif {refuse!r}: sys.exit(1)\n"
                          "else:\n"
                          "    path = pathlib.Path(args[-1])\n"
                          "    path.mkdir(parents=True)\n"
                          "    (path / '.git').write_text('fixture')\n"
                          "    (path / 'a.txt').write_text('one\\n')\n"
                          "    print(path)\n")
        script.chmod(0o700)
        return script

    def test_cheap_worktree_uses_the_repos_index(self):
        index = Path(self.repo, ".git", "index").resolve()
        alternate = Path(self.tmp, "alternate-index")
        with mock.patch.object(heavy, "CHEAP_WORKTREE", "git"), \
                mock.patch.dict(os.environ, {"GIT_INDEX_FILE": str(alternate)}):
            result = heavy.cheap_ref_command(
                ["-C", self.repo, "rev-parse", "--path-format=absolute", "--git-path", "index"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(Path(result.stdout.strip()), index)
            self.assertEqual(os.environ["GIT_INDEX_FILE"], str(alternate))

    def test_the_held_slot_lock_owns_the_cheap_worktree_tree(self):
        lock_path = Path(self.tmp, "slot-0.lock")
        with open(lock_path, "a") as lock, mock.patch.object(heavy, "CHEAP_WORKTREE", "sh"):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = heavy.cheap_ref_command(["-c", 'printf %s "$CHEAP_WORKTREE_OWNER"'], lock=lock)
        self.assertEqual(result.stdout, "lock:" + str(lock_path.resolve()))

    def test_agent_ref_checkout_uses_cheap_worktree_and_force_removes(self):
        with mock.patch.object(heavy.sys, "platform", "linux"), \
                mock.patch.object(heavy, "caller_name", return_value=heavy.AGENT_HOME_HOST), \
                mock.patch.object(heavy, "CHEAP_WORKTREE", str(self.fake_cheap_worktree())), \
                mock.patch.object(heavy.home_work, "caller_in_agent_slice", return_value=True), \
                mock.patch.object(heavy.home_work, "copy_scope_argv", side_effect=lambda argv: argv) as scope:
            path = Path(heavy.ref_checkout(self.repo, self.commit, {}))
            self.assertEqual(path.parent.parent, Path(self.tmp, "cow").resolve())
            self.assertEqual((path / "a.txt").read_text(), "one\n")
            self.assertEqual(scope.call_args.args[0][-3:], [self.repo, self.commit, str(path)])
            self.assertEqual(cleanup.clean_slot_trees(heavy.WORKTREE_SLOT_DIR, 0)["deleted"], [])
            (path / "disposable").touch()
            heavy.ref_release_checkout()
            self.assertFalse(path.exists())

    def test_agent_ref_refusal_uses_existing_checkout_and_counts_fallback(self):
        with mock.patch.object(heavy.sys, "platform", "linux"), \
                mock.patch.object(heavy, "caller_name", return_value=heavy.AGENT_HOME_HOST), \
                mock.patch.object(heavy, "CHEAP_WORKTREE", str(self.fake_cheap_worktree(refuse=True))), \
                mock.patch.object(heavy.home_work, "caller_in_agent_slice", return_value=True), \
                mock.patch.object(heavy.home_work, "copy_scope_argv", side_effect=lambda argv: argv) as scope:
            path = heavy.ref_checkout(self.repo, self.commit, {})
            self.assertEqual(path, os.path.join(self.base, "slot-0", "repo"))
            self.assertTrue(os.path.isfile(os.path.join(path, "a.txt")))
            self.assertEqual(scope.call_args.args[0], ["git", "-C", self.repo, "-c", "core.hooksPath=/dev/null",
                                                      "worktree", "add", "--force", "--detach", path, self.commit])
            events = [json.loads(line) for line in Path(self.tmp, "cheap-worktree.jsonl").read_text().splitlines()]
            self.assertEqual([(row["event"], row["exit"]) for row in events], [("fallback", 1)])

    def test_sweep_removes_checkout_after_sigkill(self):
        fake = self.fake_cheap_worktree()
        child = """
import sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import heavy
heavy.DATA, heavy.WORKTREE_SLOT_DIR, heavy.CHEAP_WORKTREE, heavy.INSTALLED_CONFIG = sys.argv[2:6]
heavy.say = lambda msg: None
with patch.object(heavy.sys, "platform", "linux"), patch.object(heavy, "caller_name", return_value=heavy.AGENT_HOME_HOST), patch.object(heavy.home_work, "caller_in_agent_slice", return_value=False):
    print(heavy.ref_checkout(sys.argv[6], sys.argv[7], {}), flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, "-B", "-c", child, os.path.join(ROOT, "router"),
                               self.tmp, heavy.WORKTREE_SLOT_DIR, str(fake), self.config, self.repo, self.commit],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            try:
                path = Path(proc.stdout.readline().strip())
                self.assertTrue(path.is_absolute() and (path / "a.txt").is_file())
            finally:
                proc.kill()
                proc.wait(timeout=10)
        with mock.patch.object(heavy, "CHEAP_WORKTREE", str(fake)):
            result = cleanup.clean_slot_trees(heavy.WORKTREE_SLOT_DIR, 10)
        self.assertEqual([row["path"] for row in result["deleted"]], [str(path)])
        self.assertFalse(path.exists())
        self.assertEqual(result["errors"], [])

    def test_no_free_slot_is_a_wait_not_a_refusal(self):
        held = [self.hold(0), self.hold(1)]
        got = {}

        def run():
            try:
                got["path"] = heavy.ref_checkout(self.repo, self.commit)
            except BaseException as error:          # old code: RefJobError "all 16 ... slots ... are in use"
                got["error"] = error
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.4)
        self.assertNotIn("error", got)
        self.assertTrue(thread.is_alive())            # still waiting
        held[1].close()                                # a holder ends: its slot is free
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", got, got.get("error"))
        self.assertEqual(got["path"], os.path.join(self.base, "slot-1", "repo"))
        held[0].close()

    def test_a_slot_of_a_process_that_ended_is_free_again(self):
        script = ("import fcntl,sys; f=open(sys.argv[1],'a'); fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB); "
                  "print('held', flush=True); sys.stdin.readline()")
        procs = [subprocess.Popen([sys.executable, "-c", script, os.path.join(self.base, "slot-%d.lock" % i)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for i in range(2)]
        for proc in procs:
            self.assertEqual(proc.stdout.readline().strip(), "held")
        procs[0].kill()                                # the holder dies without cleanup
        procs[0].wait()
        path = heavy.ref_checkout(self.repo, self.commit)
        self.assertEqual(path, os.path.join(self.base, "slot-0", "repo"))
        procs[1].stdin.write("\n")
        procs[1].stdin.flush()
        procs[1].wait()

    def test_the_count_comes_from_config_and_a_new_slot_needs_free_disk(self):
        self.write_config(64, 0)
        self.assertEqual(heavy.ref_tree_limits(), (64, 0.0))
        held = [self.hold(i) for i in range(20)]       # more than the old 16
        path = heavy.ref_checkout(self.repo, self.commit)
        self.assertEqual(path, os.path.join(self.base, "slot-20", "repo"))
        heavy.ref_release_checkout()
        # with too little free disk no NEW slot folder is made; an existing free folder is still used
        self.write_config(64, 1e9)
        os.makedirs(os.path.join(self.base, "slot-3"), exist_ok=True)
        held[3].close()
        self.assertEqual(heavy.ref_checkout(self.repo, self.commit), os.path.join(self.base, "slot-3", "repo"))
        for lock in held:
            lock.close()

    def test_bad_config_values_fall_back(self):
        for rule in ({"max_slots": "x", "min_free_gb": -1}, {"max_slots": True}, []):
            with open(self.config, "w") as stream:
                json.dump({"worktree_slots": rule}, stream)
            self.assertEqual(heavy.ref_tree_limits(), (heavy.WORKTREE_MAX_SLOTS, 40.0))



if __name__ == "__main__":
    unittest.main()
