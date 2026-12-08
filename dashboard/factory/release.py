"""Read the live release SHA and count the landings after it."""
import datetime as dt
import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit
MAX_SOURCE_BYTES = 256 * 1024
SHA = re.compile(r"[a-f0-9]{40}", re.I)
SHA_PREFIX = re.compile(r"[a-f0-9]{7,40}", re.I)


def json_field(value, field):
    for part in field.split("."):
        value = value[int(part)] if isinstance(value, list) and part.isdecimal() else value[part]
    return value


def source_value(raw, field):
    if isinstance(raw, bytes):
        text = raw.decode().strip()
        if SHA.fullmatch(text):
            raw = text
        else:
            raw = json.loads(text)
    sha = raw if isinstance(raw, str) else json_field(raw, field)
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise ValueError("release source did not provide a full commit SHA")
    return sha.lower(), raw


def invocation(unit):
    result = subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState",
                             "-p", "ExecMainStartTimestampMonotonic", "-p", "InvocationID", "--", unit],
                            check=True, capture_output=True, text=True, timeout=5)
    properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    started = int(properties.get("ExecMainStartTimestampMonotonic", 0))
    identifier = properties.get("InvocationID")
    if properties.get("ActiveState") != "active" or not identifier or started <= 0:
        raise ValueError("release service has no active invocation")
    return identifier, started


def log_time(line):
    try:
        stamp = line.split(maxsplit=1)[0]
        if "T" in stamp:
            return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (IndexError, OSError, OverflowError, ValueError):
        pass
    return None


def log_commit(path, expression, since=None):
    """Read the last matching commit in the current log, then its numeric rotations."""
    pattern = re.compile(expression)
    path = Path(path)
    prefix = path.name + "."
    rotations = [(int(suffix), item) for item in path.parent.iterdir()
                 if item.name.startswith(prefix) and (suffix := item.name[len(prefix):]).isdecimal()
                 and item.is_file()]
    for item in (path, *(item for _, item in sorted(rotations))):
        if not item.is_file():
            continue
        commit = None
        with item.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                match = pattern.search(line)
                if not match:
                    continue
                if since is not None:
                    at = log_time(line)
                    if at is None or at < since:
                        continue
                commit = match.group(1)
        if commit:
            if not SHA_PREFIX.fullmatch(commit):
                raise ValueError("release log did not provide a commit SHA")
            return commit.lower()
    raise ValueError("release commit not found in log")


def github_commit(gh, repo, ref):
    return gh(["api", f"repos/{repo}/commits/{quote(ref, safe='')}"])


def live_commit(spec, repo, gh, caller_pointer, parse):
    kind = spec["kind"]
    field = spec.get("sha_field", "sha")
    if kind == "git_ref":
        commit = github_commit(gh, repo, spec["ref"])
        sha, _ = source_value(commit, "sha")
        return sha, parse(commit.get("commit", {}).get("committer", {}).get("date")), "GitHub ref"
    if kind == "router_callers":
        pointer = Path(spec.get("path") or caller_pointer)
        if not pointer.is_symlink():
            raise ValueError("router current pointer is not a symlink")
        sha, _ = source_value(pointer.resolve(strict=True).name, "sha")
        return sha, None, "router current pointer"
    if kind == "file":
        if spec.get("sha_pattern"):
            unit = spec.get("active_unit")
            active = invocation(unit) if unit else None
            since = None
            if active:
                started = active[1] / 1_000_000
                elapsed = time.monotonic() - started
                if elapsed < 0:
                    raise ValueError("release service start is outside this boot")
                since = time.time() - elapsed
            commit = log_commit(spec["path"], spec["sha_pattern"], since)
            if not SHA.fullmatch(commit):
                commit, _ = source_value(github_commit(gh, repo, commit), "sha")
            if active and invocation(unit) != active:
                raise ValueError("release service changed invocation during the read")
            return commit, since, "release log"
        if not Path(spec["path"]).is_file():
            raise ValueError("release source is not a regular file")
        with open(spec["path"], "rb") as stream:
            raw = stream.read(MAX_SOURCE_BYTES + 1)
        label = "release file"
    elif kind == "url":
        url = urlsplit(spec["url"])
        if url.scheme == "https" and url.netloc == "api.github.com":
            endpoint = url.path.lstrip("/") + ("?" + url.query if url.query else "")
            raw = gh(["api", endpoint])
            label = "GitHub release endpoint"
        else:
            if url.scheme not in ("http", "https"):
                raise ValueError("release URL must use HTTP or HTTPS")
            with urllib.request.urlopen(spec["url"], timeout=10) as response:
                raw = response.read(MAX_SOURCE_BYTES + 1)
            label = "release endpoint"
    else:
        raise ValueError("unknown release source")
    if isinstance(raw, bytes) and len(raw) > MAX_SOURCE_BYTES:
        raise ValueError("release source response too large")
    sha, value = source_value(raw, field)
    if isinstance(value, list) and field.partition(".")[0].isdecimal():
        value = value[int(field.partition(".")[0])]
    at = (value.get("verified") or value.get("created_at")) if isinstance(value, dict) else None
    return sha, parse(at), label


def branch_commits(gh, repo, branch, targets):
    """Read enough GitHub pages to find the required commits on the landing branch."""
    commits, seen, head = [], set(), None
    for page in range(1, 101):
        ref = quote(head or branch, safe="")
        rows = gh(["api", f"repos/{repo}/commits?sha={ref}&per_page=100&page={page}"])
        if not rows:
            break
        if head is None:
            head = rows[0]["sha"]
        commits += rows
        seen.update(commit["sha"] for commit in rows)
        if targets <= seen or len(rows) < 100:
            break
    return commits, head


def branch_release(release_sha, at, commits, head, parse, merges_only=False, source="landing branch"):
    """Walk the first-parent path from the landing head to the shipped commit."""
    by_sha = {c["sha"]: c for c in commits if c.get("sha")}
    current, seen, landings = head, set(), []
    while current != release_sha:
        if current in seen or current not in by_sha:
            return {"err": "release head not on branch first-parent history"}
        seen.add(current)
        commit = by_sha[current]
        parents = commit.get("parents") or []
        if not merges_only or len(parents) > 1:
            landings.append(commit)
        if not parents:
            return {"err": "release head not on branch first-parent history"}
        current = parents[0].get("sha") if isinstance(parents[0], dict) else parents[0]
    oldest = landings[-1] if landings else {}
    since = ((oldest.get("commit") or {}).get("committer") or {}).get("date")
    return {"sha": release_sha[:8], "at": at, "n": len(landings), "unit": "commits",
            "since": parse(since), "src": source}


def verified_lag(gh, repo, branch, ref, parse):
    """{sha, at, n, unit, since, src} of the verified ref against the head of the landing branch: n first-parent
    commits from the head back to the ref, since the committer time of the oldest of them. None while the ref does
    not exist (GitHub answers "No commit found")."""
    try:
        sha, at, label = live_commit({"kind": "git_ref", "ref": ref}, repo, gh, None, parse)
    except RuntimeError as error:
        if "No commit found" in str(error):
            return None
        raise
    commits, head = branch_commits(gh, repo, branch, {sha})
    row = branch_release(sha, at, commits, head, parse, source=label)
    return {"err": "verified is not on the %s first-parent line" % branch} if "err" in row else row


def verified_fetch(previous, projects, gh, parse, now, every):
    """{project: row} for each project that names a verified ref: verified_lag plus ref and read_at, read again once
    `every` seconds have passed. A project without the ref keeps a row with no sha; one whose read failed, an err."""
    rows = {}
    for line, project in projects.items():
        ref = project.get("verified")
        if not ref:
            continue
        old = previous.get(line)
        if old and old["ref"] == ref and now - old["read_at"] < every:
            rows[line] = old
            continue
        try:
            row = verified_lag(gh, project["github"], project["branch"], ref, parse) or {}
        except (IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as error:
            row = {"err": "verified ref unreadable: %s" % str(error)[:120]}
        rows[line] = dict(row, ref=ref, read_at=now)
    return rows


def web_root(state, receipts_dir=None):
    """The latest approved release built from MAIN, independent of later hotfixes."""
    if receipts_dir:
        receipts = []
        try:
            names = os.listdir(receipts_dir)
        except OSError:
            return None
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(receipts_dir, name), encoding="utf-8") as f:
                    receipt = json.load(f)
            except (OSError, ValueError):
                continue
            if (isinstance(receipt, dict) and receipt.get("verdict") in ("owner-approved", "owner-reviewed")
                    and receipt.get("target") and receipt.get("target") == receipt.get("main")):
                try:
                    when = dt.datetime.fromisoformat(receipt["time"].replace("Z", "+00:00")).timestamp()
                except (KeyError, TypeError, ValueError):
                    continue
                receipts.append((when, receipt))
        if not receipts:
            return None
        receipt = max(receipts, key=lambda x: x[0])[1]
        return receipt["target"]
    return (state or {}).get("sha")


class LandingCount:
    """Counts distinct feature landings after MAIN's latest approved release."""

    def __init__(self, path, receipts_dir=None):
        self.path, self.receipts_dir = path, receipts_dir
        self.root, self.off, self.n, self.since, self.size = None, None, 0, None, 0
        self._seen = set()

    @staticmethod
    def _row(line):
        try:
            x = json.loads(line)
        except ValueError:
            return None
        return x if isinstance(x, dict) else None

    def read(self, state, parse):
        root = web_root(state, self.receipts_dir)
        if not root:
            return {"err": "no approved main release receipt" if self.receipts_dir else "release-state.json: no release"}
        size = os.path.getsize(self.path)
        if root != self.root or self.off is None or size < self.size:   # new release or a rewritten file: scan for the root again
            self.root, self.off, self.n, self.since, self.size = root, None, 0, None, 0
            self._seen = set()
            with open(self.path, "rb") as f:
                pos = 0
                for line in f:
                    if root.encode() in line[:4096]:
                        x = self._row(line)
                        if x and x.get("sha") == root:
                            self.off = pos + len(line)
                    pos += len(line)
            if self.off is None:
                return {"err": "release root %s not in landings.jsonl" % root[:8]}
        with open(self.path, "rb") as f:
            f.seek(self.off)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.off += len(line)
                x = self._row(line)
                if not x or "hotfix" in str(x.get("lane") or ""):
                    continue
                sha = x.get("sha")
                if not sha or sha in self._seen:
                    continue
                self._seen.add(sha)
                self.n += 1
                t = parse(x.get("time"))
                if t and (self.since is None or t < self.since):
                    self.since = t
        self.size = size
        return {"sha": (state.get("sha") or "")[:8], "at": parse(state.get("verified")), "n": self.n, "unit": "landings",
                "since": self.since if self.n else None, "root": root[:8],
                "src": "land/release-receipts" if self.receipts_dir else "land/release-state.json"}
