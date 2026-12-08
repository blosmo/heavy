"""Collect Node test timing facts for CIQ's work-host choice."""

import hashlib
import re

_NODE_TEST = re.compile(r"(?:^|[\s'\";&|])(?:[^\s'\";&|]*/)?node\s+--test(?=\s|$)")
_TEST_FILE = re.compile(r"(?<![\w./-])(?:\./)?((?:tests?|specs?)/[A-Za-z0-9_./-]+\.[cm]?[jt]sx?)(?![\w./-])")
_LOCATION = re.compile(rb"^\s*location:\s*['\"](?:[^'\"]*/)?((?:tests?|specs?)/[A-Za-z0-9_./-]+\.[cm]?[jt]sx?):\d+")
_FAILURE = re.compile(rb"^\s*failureType:\s*['\"](hookFailed|testTimeoutFailure)['\"]")
_TIMEOUT = re.compile(rb"^\s*error:.*\btimed? out\b", re.I)
_NOT_OK = re.compile(rb"^\s*not ok \d+\b")
_DIAGNOSTIC_END = re.compile(rb"^\s*\.\.\.\s*$")


def workload_key(command):
    return hashlib.sha256(command.encode()).hexdigest()[:16] if command else None


def test_files(command):
    """Return named test files from a Node test invocation, including a shell wrapper."""
    if not _NODE_TEST.search(command or ""):
        return []
    return sorted({path for path in _TEST_FILE.findall(command) if ".." not in path.split("/")})[:64]


class TestTimeouts:
    """Recognize scoped TAP failure and timeout diagnostics without storing test output."""

    def __init__(self):
        self.files = set()
        self.failed = set()         # every test file that a "not ok" diagnostic located (any failure type)
        self.partial = b""
        self.active = False
        self.path = None
        self.failure = None
        self.timeout = False

    def feed(self, chunk):
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()[-4096:]
        for line in lines:
            if _NOT_OK.match(line):
                self.active = True
                self.path = self.failure = None
                self.timeout = False
            elif self.active:
                self.diagnostic(line)

    def diagnostic(self, line):
        if result := _LOCATION.match(line):
            name = result[1].decode()
            if ".." not in name.split("/"):
                self.path = name
        elif result := _FAILURE.match(line):
            self.failure = result[1]
        elif _TIMEOUT.search(line):
            self.timeout = True
        elif _DIAGNOSTIC_END.match(line):
            if self.path and len(self.failed) < 64:
                self.failed.add(self.path)
            if self.path and (self.failure == b"testTimeoutFailure" or self.failure == b"hookFailed" and self.timeout):
                if len(self.files) < 64:
                    self.files.add(self.path)
            self.active = False
