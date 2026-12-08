"""Read job labels, never process environments, from the local Heavy caller.

New callers publish selected identity fields in queue-state. Older callers can
be identified from their command options and snapshot seed marker on Linux.
No admission or timing field is changed.
"""
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

import factory_config as config
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

from ciq_journal import Journal

BATCH_HISTORY = 24 * 3600
GATE_TASK = re.compile(r"(?:cr-pr-gate-|pr-gate:([\w.-]+/[\w.-]+):)([\w.-]+)", re.ASCII)
GATE_TASK_PR = re.compile(r"(.+)-pr-([1-9][0-9]{0,9})", re.ASCII)
GATE_KEY = re.compile(r"([\w-]+):(?:public-tests\+)?([0-9a-f]{40})(?:\+[0-9a-f]{40})*")
AGENT_GATE_SHARD = re.compile(r"(?:^|/|\s)verify-local\.py --shard [1-4]/4(?:\s|$)")


def gate_task(task, published=False):
    """(owner/repo or None, suite, PR or None) of a gate job's task name, or None for any other task. Only the qualified
    form pr-gate:<owner/repo>:<suite>-pr-<N> names a PR, and only when the caller published none: a suite id may end in
    -pr-<N> itself (audit J3). The one parser of gate task names; shape.gate_pr reads PRs through it (audit J5)."""
    match = GATE_TASK.fullmatch(str(task or ""))
    if not match:
        return None
    slug, suite = match.groups()
    named = slug and not published and GATE_TASK_PR.fullmatch(suite)
    return (slug, named[1], int(named[2])) if named else (slug, suite, None)


def gate_targets(path):
    try:
        posted = json.loads(path.read_text()).get("posted", {})
    except (OSError, ValueError, AttributeError):
        return {}
    targets = {}
    for row in posted.values() if isinstance(posted, dict) else ():
        if not isinstance(row, dict) or row.get("state") not in ("pending", "rechecking"):
            continue
        # a PR target says "..."; a branch-head target says "main: ..." (its branch)
        said = str(row.get("detail") or row.get("description"))
        pr = re.match(r"PR ([1-9][0-9]{0,9}):", said)
        target = int(pr[1]) if pr else (re.match(r"(\S+?): ", said) or [None, None])[1]
        keys, _, selection = str(row.get("key") or "").partition(" selection:")
        tokens = keys.split()
        for index, token in enumerate(tokens):
            match = GATE_KEY.fullmatch(token)
            if match is None:
                continue
            suite, tree = match.groups()
            if index == 0 and any(re.fullmatch(r"tests:[0-9a-f]{16}", token) for token in tokens[1:]):
                targets.setdefault(("tests", tree[:12]), set()).add(target)
            names = [suite, "dashboard", "router-mac"] if suite == "router" else [suite]
            for name in names:
                if not selection or name in selection.split(","):
                    targets.setdefault((name, tree[:12]), set()).add(target)
    return targets


def repo_map(projects):
    return {project["github"].replace("/", "__"): name for name, project in projects.items() if project.get("github")}


def repo_of(root, repos=None):
    root = Path(root)
    try:
        marker = root / ".heavy-seed.json"
        if marker.is_file():
            root = Path(json.loads(marker.read_text())["worktree"])
        url = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=2).stdout.strip()
        for repo in repos if repos is not None else repo_map(config.PROJECTS):
            if url.removesuffix(".git").endswith(repo.replace("__", "/")):
                return repo
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return None


QUEUE_NUMBERS = ("cpu", "waited", "late", "ran", "paused_s", "active_wait_s")
QUEUE_TEXTS = ("job", "lane", "task", "project", "repo", "cmd", "why", "class", "host")


def queue_row_ok(row):
    """A CIQ status row the Factory can read: number fields finite numbers or absent, text fields text or absent, and
    paused with paused_s (pauses.mark writes both). Any other row is dropped and counted, never the answer (audit S14)."""
    number = lambda v: v is None or (type(v) in (int, float) and math.isfinite(v))
    return (isinstance(row, dict) and all(number(row.get(k)) for k in QUEUE_NUMBERS)
            and all(isinstance(row.get(k), (str, type(None))) for k in QUEUE_TEXTS) and ("paused" in row) == ("paused_s" in row))


class Reader:
    def __init__(self, state, worker_task=None, proc="/proc", batch_events=None, *, gate_root=None, gate_default_repo=None):
        self.state, self.proc = Path(state), Path(proc)
        self.worker_task = worker_task or (lambda worker: None)
        self.cache = {}
        self.repos = repo_map(config.PROJECTS)
        self.batch_events = Journal(batch_events, accept=lambda row: isinstance(row.get("merge_batch"), dict)) if batch_events else None
        self.batch_ids = {}
        self.gate_root, self.gate_default_repo = gate_root, gate_default_repo
        self.gate_cache, self.gate_revisions = {}, {}

    def identity(self, row):
        pid, key = row.get("pid"), row.get("job")
        if not isinstance(pid, int) or pid <= 0 or not key:
            return {}
        try:
            record = json.loads((self.state / f"{pid}.json").read_text())
            if not isinstance(record, dict):
                record = {}
            if record.get("job") and record.get("job") != key:
                return {}  # PID belongs to a different local job; do not use it as a fallback
            if record.get("job") == key and record.get("pid") == pid:
                found = {k: record[k] for k in ("repo", "project", "task", "caller_job", "worker", "pr") if record.get(k)}
                if "pr" in record and not record["pr"]:
                    found["pr"] = None   # the caller published no PR: a branch-head gate run (HEAVY_GATE_PR unset)
                return found
        except (OSError, ValueError, TypeError):
            pass
        if key in self.cache:
            return self.cache[key]
        record = {}
        try:
            process = self.proc / str(pid)
            with (process / "cmdline").open("rb") as stream:
                args = stream.read(65536).decode(errors="replace").split("\0")
            # Read only Heavy caller arguments. Never inspect a worker's argv or environment.
            if not any(Path(a).name in ("heavy", "heavy.py") for a in args[:3]):
                return {}
            root = (process / "cwd").resolve(strict=True)
            if not str(root).endswith(str(row.get("project") or "")):
                return {}  # legacy status carries the cwd suffix; exclude reused/remote PIDs
            repo = repo_of(root, self.repos)
            if repo:
                record.update(repo=repo, project=self.repos[repo])
            options = args[:args.index("--")] if "--" in args else args
            if "--task" in options:
                i = options.index("--task")
                if i + 1 < len(options):
                    record["task"] = options[i + 1]
            owners = re.findall(r"/task-(\d+)(?=/|$)", str(root))
            if owners:
                record["caller_job"] = int(owners[-1])
            worker = re.search(T(r"/{agent}-w(\d+)/"), str(root))
            if worker:
                record["worker"] = worker.group(1)
                task = self.worker_task(int(worker.group(1)))
                if task:
                    record["caller_job"] = task
        except (OSError, ValueError, RuntimeError):
            return {}
        if record:
            self.cache[key] = record
        return record

    def read_batch_ids(self, status):
        if self.batch_events is None:
            return
        live = {row.get("job") for state in ("running", "waiting")
                for row in status.get(state) or () if row.get("lane") == "batch"}
        at = status.get("at", float("inf"))
        since = status.get("at", time.time()) - BATCH_HISTORY
        for stamp, event in self.batch_events.update(since):
            key = event.get("job")
            if key and (key in live or stamp > at):
                self.batch_ids[key] = (stamp, event["merge_batch"])
        # A submit can arrive between the status response and this log read.
        self.batch_ids = {key: value for key, value in self.batch_ids.items() if key in live or value[0] > at}

    def native_gate_pr(self, row, task, heads):
        pid = row.get("pid")
        if not heads or type(pid) is not int or pid <= 0:
            return None
        key = (row["job"], pid, task)
        revision = self.gate_revisions.get(key)
        if revision is None:
            try:
                checkout = (self.proc / str(pid) / "cwd").resolve(strict=True)
                # Heavy uses the checkout path as the task for an unnamed ref job.
                if task != f"{checkout}:." or not re.fullmatch(r"heavy-ref-[0-9a-f]{16}", checkout.parent.name):
                    return None
                result = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--verify", "HEAD"],
                                        capture_output=True, text=True, timeout=2)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                return None
            revision = result.stdout.strip()
            if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", revision):
                return None
            self.gate_revisions[key] = revision
        return heads.get(revision)

    def gate_identity(self, row, archive, heads):
        task = str(row.get("task") or "")
        enrolled = {repo.lower(): repo for repo in self.repos}
        reported = str(row.get("repo") or "").replace("/", "__")
        reported = enrolled.get(reported.lower(), reported)
        project = self.repos.get(reported)
        if project == T("{agent}") and row.get("lane") == "gate":
            if task == T("{agent}-related-gate") or AGENT_GATE_SHARD.search(row.get("cmd") or ""):
                identity = {"project": project, "factory_gate": "verify"}
                if not row.get("pr") and (pr := self.native_gate_pr(row, task, heads)):
                    identity["pr"] = pr
                return identity

        parsed = gate_task(task, "pr" in row)
        if not parsed:
            return {}
        slug, suite, named = parsed
        qualified = slug and enrolled.get(slug.lower().replace("/", "__"), slug.replace("/", "__"))
        if qualified and (qualified not in self.repos or project and reported != qualified):
            return {}
        if project and (row.get("pr") or not self.gate_root):
            return dict(project=project, factory_gate=suite, **({"pr": named} if named else {}))

        tree = None
        # the gate runs each suite in its archive folder <suite>-<tree>-<random>; Heavy reports the project, so read the folder
        prefix = r"tests(?:-\d+)?" if suite == "tests" else re.escape(suite)
        for name in (Path(str(archive or "")).name, self.checkout_name(row)):
            tree = tree or re.fullmatch(prefix + r"-([0-9a-f]{12})(?:\.[0-9a-f]{7})*-[\w-]+", name or "")
        found = {}
        for repo, name in self.repos.items():
            if qualified and repo != qualified or project and repo != reported:
                continue
            parts = repo.split("__", 1)
            if len(parts) != 2 or any(not re.fullmatch(r"[\w.-]+", part) or part in (".", "..") for part in parts):
                continue
            candidates = None
            if tree and self.gate_root is not None:
                root = self.gate_root if repo == self.gate_default_repo else self.gate_root.joinpath("repos", *parts)
                candidates = self.archive_targets(root / "results.json").get((suite, tree[1]))
            if qualified or candidates:
                found[repo] = name, candidates or set()
        if len(found) == 1:
            repo, (name, candidates) = next(iter(found.items()))
            prs = {c for c in candidates if isinstance(c, int)}
            branches = {c for c in candidates if isinstance(c, str)}
            identity = {"repo": repo, "project": name, "factory_gate": suite}
            if row.get("pr"):
                return identity
            if named:
                identity["pr"] = named
            elif "pr" in row:   # published without a PR: a branch-head run
                if len(branches) == 1:
                    identity["gate_head"] = next(iter(branches))
            elif len(prs) == 1 and not branches:
                identity["pr"] = next(iter(prs))
            return identity
        return {"project": project, "factory_gate": suite} if project else {}

    def checkout_name(self, row):
        pid = row.get("pid")
        if type(pid) is not int or pid <= 0:
            return None
        try:
            return Path(os.readlink(self.proc / str(pid) / "cwd")).name
        except OSError:
            return None

    def archive_targets(self, path):
        try:
            st = path.stat()
            stamp = st.st_mtime_ns, st.st_size, st.st_ino
        except OSError:
            return {}
        cached = self.gate_cache.get(path)
        if cached is None or cached[0] != stamp:
            cached = self.gate_cache[path] = stamp, gate_targets(path)
        return cached[1]

    def enrich(self, status, projects=None, open_prs=None):
        self.read_batch_ids(status)
        if projects is not None:
            repos = repo_map(projects)
            if repos != self.repos:
                self.repos = repos
                self.cache.clear()
        agent = (config.PROJECTS if projects is None else projects).get(T("{agent}"), {})
        source = config.pr_source_key(agent["github"], agent["branch"]) if agent.get("github") and agent.get("branch") else None
        snapshot = (open_prs or {}).get(source, {})
        heads = snapshot.get("heads", {}) if not snapshot.get("err") else {}
        live = set()
        result = dict(status, bad_rows=0)
        for state in ("running", "waiting"):
            rows = []
            for row in status.get(state) or []:
                if not queue_row_ok(row) or not queue_row_ok(enriched := dict(row, **self.identity(row))):
                    result["bad_rows"] += 1
                    continue
                live.add(row.get("job"))
                enriched.update(self.gate_identity(enriched, row.get("project"), heads))
                if row.get("lane") == "batch" and not row.get("merge_batch") and row.get("job") in self.batch_ids:
                    enriched["merge_batch"] = self.batch_ids[row["job"]][1]
                rows.append(enriched)
            result[state] = rows
        self.cache = {key: val for key, val in self.cache.items() if key in live}
        self.gate_revisions = {key: val for key, val in self.gate_revisions.items() if key[0] in live}
        return result
