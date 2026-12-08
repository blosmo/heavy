"""One per-test-file result record for every runner, read from the job's console output.

Record (one JSON line per file and attempt in DATA/test-results.jsonl):
  {"v": 1, "file", "runner", "outcome", "seconds", "cases", "attempt", "job", "host", "load", "tree"}
outcome: pass, fail, skip or timeout. A file whose outcome the output does not show gets no record.

Adapters: Python `unittest -v` lines; Vitest's default per-file lines; `node --test` with the files named in the
command (one exit code for all of them; failed files from the TAP `location:` lines or the spec reporter's
`test at FILE:LINE:COL` lines); `HEAVY_UNIT <outcome> <name>
[seconds]` lines from a wrapper that runs its own units. When a wrapper prints them, they are the only records.
A land tool's runners name their units in their own lines (NAMED_LINES): `unit:<file>`, `fault:<id>` and
`core:<file>`, the names that the runners accept in HEAVY_RERUN_UNITS.
A file or unit that failed once in the job stays failed: a runner's own in-job retry that passes does not hide it.
"""

from contextlib import suppress
import json
import math
import os
import re
import shlex
import sys

import work_timing

OUTCOMES = ("pass", "fail", "skip", "timeout")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_UNITTEST = re.compile(r"^(\w+) \(([\w.]+)\) \.\.\. (ok|FAIL|ERROR|skipped|expected failure|unexpected success)")
_VITEST = re.compile(r"^\s*([✓√×❯↓])\s+(\S+?\.[cm]?[jt]sx?)\s+\((\d+) tests?((?: \| \d+ \w+)*)\)(?:\s+(\d+)\s*ms)?")
_TAP_LOCATION = re.compile(r"^\s*location:\s*['\"](.+?):\d+(?::\d+)?['\"]")
_SPEC_LOCATION = re.compile(r"^\s*test at (\S+?):\d+:\d+\s*$")      # the spec reporter's failing-test lines
_HEAVY_UNIT = re.compile(r"^HEAVY_UNIT (pass|fail|skip|timeout) (\S{1,200})(?: (\d+(?:\.\d+)?))?\s*$")
_CORE_START = re.compile(
    r"^\[startup\] (core:tests/\S{1,200}?\.mjs): starting process; app port \d+, inspector port \d+\s*$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_FAILED = ("fail", "timeout")
_FAULT_OUTCOMES = {"pass": "pass", "fail": "fail", "hang": "timeout", "missing": "fail"}   # fault_runner.FAULT_OUTCOMES


def _unit_file(found):
    """check-unit-baseline.mjs, once per file of the first pass. A file with failures may only fail known baseline
    cases, so only a clean file is a record here; NEW_FAILURE names the failed ones."""
    row = json.loads(found.group(1))
    name = row["file"]
    if row["failures"] == 0 and isinstance(name, str) and len(name) <= 200 and not _CONTROL.search(name):
        yield "unit:" + name, "pass", float(row["seconds"])


def _fault_cases(found):
    """fault_gate (FAULT_RESULT) and fault_probe (FAULT_CASE_RESULT): {"cases": [{"id", "status", "durationMs"}]}."""
    for case in json.loads(found.group(1))["cases"]:
        if type(case["id"]) is int:
            ms = case.get("durationMs")
            yield "fault:%d" % case["id"], _FAULT_OUTCOMES[case["status"]], ms / 1000 if ms is not None else None


NAMED_LINES = (    # (exact line pattern, its units); a line that does not parse is no record
    (re.compile(r"^UNIT_FILE (\{.*\})\s*$"), _unit_file),
    (re.compile(r"^NEW_FAILURE (\S{1,200}) :: "), lambda found: [("unit:" + found.group(1), "fail", None)]),
    (re.compile(r"^FAULT(?:_CASE)?_RESULT (\{.*\})\s*$"), _fault_cases),
    (re.compile(r"^CORE FAIL (tests/\S{1,200}?\.mjs): "), lambda found: [("core:" + found.group(1), "fail", None)]),
    (re.compile(r"^CORE PASS (tests/\S{1,200}?\.mjs) checks=[1-9]\d*\s*$"),       # the core harness's footer
     lambda found: [("core:" + found.group(1), "pass", None)]),
)


def _keep_failed(store, name, record):
    """Store a file's record, unless the file already failed in this job."""
    if (store.get(name) or {}).get("outcome") not in _FAILED or record["outcome"] in _FAILED:
        store[name] = record


def _core_files(command):
    """Names of directly invoked specs."""
    try:
        argv = shlex.split(command or "")
    except ValueError:
        return set()
    return {"core:" + arg.removeprefix("./") for word, arg in zip(argv, argv[1:]) if os.path.basename(word) == "node"}


def _relative_records(records):
    kept = [record for record in records if not any(part.startswith("/") for part in record["file"].split(":"))]
    omitted = len(records) - len(kept)
    if omitted:
        with suppress(BrokenPipeError):
            print(f"[heavy] ignored rerun unit names with an absolute path component (count={omitted})", file=sys.stderr)
    return kept


class Collector:
    """Feed it the console output in chunks; results() gives one dict per test file."""

    def __init__(self):
        self.rest = b""
        self.unittest = {}
        self.vitest = {}
        self.locations = set()
        self.units = {}
        self.named = {}
        self.core_started = set()

    def feed(self, chunk):
        lines = (self.rest + chunk).split(b"\n")
        self.rest = lines.pop()[-65536:]
        for raw in lines:
            self.line(_ANSI.sub("", raw.decode("utf-8", "replace")))

    def line(self, text):
        found = _CORE_START.match(text)
        if found:
            self.core_started.add(found.group(1))
            return
        found = _HEAVY_UNIT.match(text)
        if found:
            outcome, name, seconds = found.groups()
            self.units[name] = {"outcome": outcome, "seconds": float(seconds) if seconds else None}
            return
        found = _UNITTEST.match(text)
        if found:
            method, dotted, word = found.groups()
            parts = dotted.split(".")
            if parts[-1] == method:
                parts.pop()
            if len(parts) >= 2:
                cases = self.unittest.setdefault("/".join(parts[:-1]) + ".py", {"pass": 0, "fail": 0, "skip": 0})
                cases["pass" if word in ("ok", "expected failure") else "skip" if word == "skipped" else "fail"] += 1
            return
        found = _VITEST.match(text)
        if found:
            mark, path, tests, extra, ms = found.groups()
            failed = sum(int(n) for n, kind in re.findall(r"(\d+) (\w+)", extra or "") if kind == "failed")
            skipped = int(tests) if mark == "↓" else sum(int(n) for n, kind in re.findall(r"(\d+) (\w+)", extra or "")
                                                          if kind in ("skipped", "todo"))
            outcome = "fail" if mark in "×❯" or failed else "skip" if mark == "↓" else "pass"
            _keep_failed(self.vitest, path, {"outcome": outcome, "seconds": int(ms) / 1000 if ms else None,
                                             "cases": {"pass": int(tests) - failed - skipped, "fail": failed, "skip": skipped}})
            return
        for pattern, units in NAMED_LINES:
            found = pattern.match(text)
            if found:
                try:
                    parsed = list(units(found))
                except (ValueError, KeyError, TypeError, AttributeError):
                    parsed = []
                for name, outcome, seconds in parsed:
                    _keep_failed(self.named, name, {"outcome": outcome, "seconds": seconds})
                return
        found = _TAP_LOCATION.match(text) or _SPEC_LOCATION.match(text)
        if found:
            self.locations.add(found.group(1).replace("file://", ""))

    def results(self, command, exit_code, timeouts=()):
        """-> [{"file", "runner", "outcome", "seconds", "cases"}]."""
        if self.rest:
            self.line(_ANSI.sub("", self.rest.decode("utf-8", "replace")))
            self.rest = b""
        if self.units:
            return _relative_records([dict(file=f, runner="wrapper", cases=None, **r) for f, r in sorted(self.units.items())])
        out = [dict(file=f, runner="vitest", **r) for f, r in sorted(self.vitest.items())]
        named = work_timing.test_files(command)
        if not named and self.named:
            core = self.core_started | _core_files(command) if any(f.startswith("core:") for f in self.named) else ()
            out += [dict(file=f, runner="wrapper", cases=None, **r) for f, r in sorted(self.named.items())
                    if not f.startswith("core:") or f in core]
        for f, cases in sorted(self.unittest.items()):
            out.append(dict(file=f, runner="unittest", outcome="fail" if cases["fail"] else
                            "skip" if not cases["pass"] else "pass", seconds=None, cases=cases))
        if named and not out:
            timed_out = set(timeouts or ())
            failed = {f for f in named if any(loc == f or loc.endswith("/" + f) for loc in self.locations)}
            for f in named:
                if f in timed_out:
                    outcome = "timeout"
                elif exit_code == 0:
                    outcome = "pass"
                elif f in failed:
                    outcome = "fail"
                else:
                    continue
                out.append(dict(file=f, runner="node-test", outcome=outcome, seconds=None, cases=None))
        return _relative_records(out)


def records(results, *, job, attempt, host, load, tree):
    rows = []
    for r in results:
        seconds = r["seconds"]
        if seconds is not None and not math.isfinite(seconds):
            seconds = None
        rows.append(dict(v=1, file=r["file"], runner=r["runner"], outcome=r["outcome"], seconds=seconds,
                         cases=r["cases"], attempt=attempt, job=job, host=host, load=load, tree=tree))
    return rows
