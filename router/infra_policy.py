"""Infrastructure verdicts and shared, class-scoped host health state."""

import contextlib
import fcntl
import json
import os
import re
import time


def classify(stage, rc, reason="", transport=False):
    text = (reason or "").lower()
    if transport:
        return "infra", "transport failure"
    if stage in ("copy_in", "copy_back") and rc:
        return "infra", stage.replace("_", " ") + " failed"
    if rc == 98 and stage != "execution":
        return "infra", "exit 98"
    if stage == "launcher" and rc == 255:
        return "infra", "launcher exit %s" % rc
    if rc and stage in ("preflight", "preparation", "install", "launcher"):  # never scan user-command output: test logs can mention node_modules/ENOSPC
        checks = (
            (r"\benospc\b|no space left on device|disk (?:is )?full", "disk full"),
            (r"unmounted|not mounted|missing volume|volume .*missing", "volume unavailable"),
            (r"docker.*(?:socket|daemon).*(?:fail|refused|unavailable|connect|permission|not running)", "Docker unavailable"),
        )
        for pattern, label in checks:
            if re.search(pattern, text):
                return "infra", label
        if stage in ("preparation", "install") and re.search(r"\b(econnreset|etimedout|eai_again)\b", text):
            return "infra", "install network error"
    return ("success", "completed") if rc == 0 else ("command", "command or unclassified preparation failure")


class HealthStore:
    def __init__(self, path, drain_s=60, window_s=600, threshold=2, clock=time.time):
        self.path = path
        self.drain_s = drain_s
        self.window_s = window_s
        self.threshold = threshold
        self.clock = clock

    @contextlib.contextmanager
    def _locked(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with open(self.path) as source:
                    state = json.load(source)
                if not isinstance(state, dict):
                    state = {}
            except (OSError, ValueError):
                state = {}
            yield state
            temporary = self.path + ".%d.tmp" % os.getpid()
            with open(temporary, "w") as out:
                json.dump(state, out)
            os.replace(temporary, self.path)

    @staticmethod
    def _key(host, job_class):
        return json.dumps([host, job_class], separators=(",", ":"))

    def snapshot(self):
        with self._locked() as state:
            return dict(state)

    def drained(self, host, job_class):
        with self._locked() as state:
            record = state.get(self._key(host, job_class)) or {}
            return dict(record) if record.get("until", 0) > self.clock() else None

    def fail(self, host, job_class, reason, preflight=False):
        now = self.clock()
        with self._locked() as state:
            key = self._key(host, job_class)
            record = state.setdefault(key, {})
            failures = [t for t in record.get("failures", []) if now - self.window_s <= t <= now]
            if not preflight:
                failures.append(now)
            record["failures"] = failures
            if preflight or len(failures) >= self.threshold:
                record.update(until=now + self.drain_s, reason=reason, host=host, job_class=job_class)
                return True
            return False

    def passed(self, host, job_class):
        with self._locked() as state:
            key = self._key(host, job_class)
            record = state.get(key)
            if record and record.get("until", 0) and record["until"] <= self.clock():
                state.pop(key, None)
