"""Peak-based CPU reservations.

Why: the live reservation is the p90 of a job's AVERAGE cpu (resources.cpu) by task+shape or kind. Fan-out jobs
peak far above their average (a unit-test batch reserved 1.65 CPUs and used 6.30; verify-local.py reserves 2.1
and peaks 3.8 in 98% of runs), so the minis fill to load 15-25 on 10 cores against a target of 12 and then refuse
even tiny jobs. This module reserves the p90 of the measured PEAK (resources.cpu_peak, the runner's 5 s process-tree
maximum) per signature = (repo, class, command family), with conservative class defaults for unknown signatures,
fan-out counted, worker caps for known runners, a bounded tiny lane and a per-host browser cap.

class_enforced() names the classes whose peak reservation is the job's CPU ask. Every function here is pure or
best-effort: a failure must never block a job.
"""

import hashlib
import math
import os
import re
import shlex

import site_config
from site_names import T

LOCAL_HOST = site_config.get("hosts.local_alias")
from placement import DEFAULTS, NUM_RX, command_family, command_shape, percentile, positive, task_shape

# Conservative class defaults for unknown signatures: p90 of cpu_peak per resource kind over 32,762 measured mini
# jobs (test 3.24, browser 4.44, typecheck 2.50, lint 2.10, docker/services ~0 but Docker daemon
# work is outside the tree, script 8.88 dominated by the pacing job which has its own signature). Rounded up.
CLASS_DEFAULTS = {"browser": 4.5, "docker/services": 2.5, "test": 3.5, "typecheck": 2.5, "lint": 2.5,
                  "script": 3.0, "other": 3.0}

SETTINGS = {
    "percentile": 0.9,
    "min_samples": 5,
    "history_n": 100,
    "margin_cpus": 0.25,
    "floor_cpus": 0.5,
    "class_defaults": CLASS_DEFAULTS,
    # One inline wrapper can serve jobs of very different sizes (a thin gate runs
    # 1 file or 1,100 files through the same python3 -c body), so its family p90 (9.65 CPUs) charged a 1-file gate
    # that peaks at 1.6 CPUs. With size_buckets, a job that declares HEAVY_RESERVE_CPUS first uses the learned peaks
    # of the same family AND the same declared size (0.5-CPU steps), once that bucket has size_min_samples runs;
    # until then the old buckets decide. The charge stays a learned peak and never drops below the declaration.
    "size_min_samples": 10,
    # pinned_min_idle_pct: the tiny lane for a strict pin under the load gate needs only this much real
    # idle (0 = any; the "no real CPU idle" check still applies): the local agent's 0-CPU 4 s probes are the typical case.
    # control.sh inspect = the local agent's 4 s, 0-CPU host probe (kind docker/services, so the kind floor would otherwise apply)
    "tiny": {"max_cpus": 1.0, "slots": 2, "min_idle_pct": 10, "pinned_min_idle_pct": 0,
             "patterns": [r"^/bin/(echo|hostname|true|date)\b", r"(^|/)control\.sh inspect\b"]},
    # kinds whose CPU runs outside the measured process tree (Docker daemon): a measured p90 of ~0 must not make
    # them tiny; their estimate is floored at the class default.
    "kind_floor": {"docker/services": 2.5},
    # classes whose peak decision replaces the live gate, and whether the tiny lane admits
    "enforce": {"classes": ["compute", "generic", "browser"]},
    # The short lane. A job is short when its own run history (the rows of History.estimate, at least
    # min_samples runs) has a p90 run time of at most max_run_s and it asks at most max_cpus (and is not tiny).
    # heavy records the short flag in the job's registration and timing record.
    "short": {"max_run_s": 60, "max_cpus": 3.5, "min_samples": 5, "unknown": False},
}


# The host names of lease providers (heavy adds its provider id): their history rows are no host's CPU history.
LEASE_HOSTS = set()

# Vitest workers of the one project whose vitest jobs held 11 to 15.5 GB (real footprint) on the 16 GB minis.
VITEST_CAPPED_PROJECT = T("{app}")
VITEST_WORKERS = 1
VITEST_GB_PER_WORKER = 5
VITEST_HOST_WORKERS_MAX = 6
VITEST_GATE_WORKERS = (2, 3)
AGENT_TEST_PARTS_MAX = 8


def class_enforced(settings, cls):
    """True when <cls> is inside the enforce scope."""
    return cls in settings["enforce"]["classes"]


# ---------------------------------------------------------------- signatures
_HEX_RX = re.compile(r"\b[0-9a-f]{7,}\b")
_PATH_RX = re.compile(r"/[^\s'\"]+")
_ARCHIVE_SUITE_TASKS = {"cr-pr-gate-export-guard", "cr-pr-gate-router-mac", "cr-pr-gate-dashboard",
                        "cr-pr-gate-tests", "cr-pr-gate-router"}


def _normalize(text):
    def path(match):
        last = match.group(0).rsplit("/", 1)[-1]
        return "<path." + last.rsplit(".", 1)[-1][:8] + ">" if "." in last else "<path>"
    text = _PATH_RX.sub(path, text)
    text = _HEX_RX.sub("<hex>", text)
    text = NUM_RX.sub("<n>", text)
    return re.sub(r"\s+", " ", text).strip()


def inline_family(command):
    """Identity for commands command_family() rejects (python3 -c CODE, sh -c SCRIPT, node -e CODE, ./script.sh
    args, pipelines): program + a hash of the normalized code body (inline source only, never its arguments, so
    one wrapper with different test lists is one family). None when nothing usable is found."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
        words.pop(0)
    if not words:
        return None
    program = words[0].rsplit("/", 1)[-1]
    program = re.sub(r"python[23](?:\.\d+)?", "python", program)
    body = None
    for index, word in enumerate(words[1:], 1):
        if word in ("-c", "--command", "-e", "--eval", "-p", "--print") and index + 1 < len(words):
            body = words[index + 1]
            break
        if word.startswith(("--command=", "--eval=", "--print=")):
            body = word.split("=", 1)[1]
            break
        if not word.startswith("-"):
            break
    if body is None:
        body = " ".join(words[:3])
        digest = hashlib.sha1(_normalize(body).encode()).hexdigest()[:10]
        return "inline:%s:argv:%s" % (program, digest)
    digest = hashlib.sha1(_normalize(body[:4000]).encode()).hexdigest()[:10]
    return "inline:%s:%s" % (program, digest)


def family_of(command):
    family = command_family(command or "")
    return family or inline_family(command or "")


def size_key(declared):
    """The declared CPU ask (HEAVY_RESERVE_CPUS) as a history label in 0.5-CPU steps ("declared-3.5");
    None when absent, zero or not a number."""
    value = positive(declared)
    if not value:
        return None
    return "declared-%g" % (max(0.5, round(value * 2) / 2))


def archive_suite_family(repo, task):
    """Use the gate's stable task for these suite archives, which have no Git origin."""
    return task if not repo and task in _ARCHIVE_SUITE_TASKS else None


def signature(repo, cls, command, task=None, root=None, declared=None):
    family = archive_suite_family(repo, task) or family_of(command)
    sig = {"repo": repo, "class": cls, "family": family, "task_shape": task_shape(task, root)}
    size = size_key(declared)
    if size:
        sig["size"] = size
    return sig


# ---------------------------------------------------------------- history
FANOUT_RX = re.compile(r"(^|[\s/;&|(])(vitest|jest|pytest|node\s+--test|cargo\s+(test|build)|go\s+(test|build)|make\b|playwright)(\s|$)")


def row_repo(row):
    repo = row.get("repo")
    if repo:
        return repo
    seed = row.get("git_seed") or {}
    return seed.get("mirror") if isinstance(seed, dict) else None


def vitest_family(family):
    return isinstance(family, str) and family.startswith('v2:["vitest",')


def vitest_workers(value):
    """Read the worker cap sent to Vitest."""
    value = str(value)
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,3}", value) else None


def recorded_vitest_workers(row):
    if "vitest_workers" in row:
        return vitest_workers(row["vitest_workers"])
    notes = row.get("runner_caps")
    for note in notes if isinstance(notes, (list, tuple)) else ():
        if isinstance(note, str) and note.startswith("VITEST_MAX_WORKERS="):
            return vitest_workers(note.split("=", 1)[1])
    return None


class PeakHistory:
    """cpu_peak samples by fine (repo, class, family), task shape (repo, class, task_shape) and coarse (class,
    family) buckets, newest last. Rows of every exit code count: a failing suite still used its CPU."""

    def __init__(self, rows=(), settings=None):
        self.settings = settings or SETTINGS
        self.fine = {}
        self.shape = {}
        self.coarse = {}
        self.family = {}           # (family) over every repo and non-browser class (see lookup)
        self.sized_fine = {}       # (repo, class, family, size) and (class, family, size)
        self.sized_coarse = {}
        self.vitest_by_workers = {}
        self.count = 0
        def timestamp(row):
            return row.get("ts") or ""
        for row in sorted(rows, key=timestamp):
            self.add(row)

    def add(self, row):
        resources = row.get("resources") or {}
        peak = positive(resources.get("cpu_peak"))
        if peak is None or not row.get("cmd") or row.get("host") in (None, LOCAL_HOST) or row.get("host") in LEASE_HOSTS:
            return
        cls = row.get("class")
        repo = row_repo(row)
        family = (archive_suite_family(row.get("signature_repo", repo), row.get("task"))
                  or row.get("signature_family") or family_of(row["cmd"]))
        self.count += 1
        if family:
            if repo:
                self.fine.setdefault((repo, cls, family), []).append(peak)
            self.coarse.setdefault((cls, family), []).append(peak)
            if cls != "browser":
                self.family.setdefault(family, []).append(peak)
            size = row.get("signature_size")
            if isinstance(size, str) and size:
                if repo:
                    self.sized_fine.setdefault((repo, cls, family, size), []).append(peak)
                self.sized_coarse.setdefault((cls, family, size), []).append(peak)
            signed_repo = row.get("signature_repo", repo)
            if signed_repo and vitest_family(family) and (workers := recorded_vitest_workers(row)):
                size = size if isinstance(size, str) and size else None
                by_workers = self.vitest_by_workers.setdefault((signed_repo, cls, family, size), {})
                by_workers.setdefault(workers, []).append(peak)
        shape = row.get("signature_task_shape") or task_shape(row.get("task"), row.get("worktree"))
        if shape and repo:
            self.shape.setdefault((repo, cls, shape), []).append(peak)

    def lookup(self, sig):
        """-> (values, source) for the most specific bucket with >= min_samples."""
        minimum = max(1, int(self.settings.get("min_samples", 5)))
        count = max(minimum, int(self.settings.get("history_n", 100)))
        repo, cls, family, shape = sig.get("repo"), sig.get("class"), sig.get("family"), sig.get("task_shape")
        size = sig.get("size")
        if size and family:
            sized = max(minimum, int(self.settings.get("size_min_samples", 10)))
            for source, values in (("fine+size", self.sized_fine.get((repo, cls, family, size)) if repo else None),
                                   ("coarse+size", self.sized_coarse.get((cls, family, size)))):
                values = (values or [])[-count:]
                if len(values) >= sized:
                    return values, source
        candidates = (("fine", self.fine.get((repo, cls, family)) if repo and family else None),
                      ("task-shape", self.shape.get((repo, cls, shape)) if repo and shape else None),
                      ("coarse", self.coarse.get((cls, family)) if family else None),
                      # The same command in another repo or class (compute vs generic) is
                      # the next best measure. Without it, a command new to a repo (a worktree's `python3 -m unittest`,
                      # verify-local.py) got the class default 3.5-4.5 CPUs while its runs elsewhere peaked 0.7-1.0.
                      # Not for browser jobs (their CPU is the browser's, not the command's).
                      ("family", self.family.get(family) if family and cls != "browser" else None))
        for source, values in candidates:
            values = (values or [])[-count:]
            if len(values) >= minimum:
                return values, source
        return [], "class-default"

    def few(self, sig):
        """The samples of the most specific bucket that has some runs but fewer than
        min_samples (the same order as lookup), or []. reserve() never charges more than these runs used."""
        repo, cls, family, shape = sig.get("repo"), sig.get("class"), sig.get("family"), sig.get("task_shape")
        for values in (self.fine.get((repo, cls, family)) if repo and family else None,
                       self.shape.get((repo, cls, shape)) if repo and shape else None,
                       self.coarse.get((cls, family)) if family else None,
                       self.family.get(family) if family and cls != "browser" else None):
            if values:
                return list(values)
        return []

    def family_p90(self, sig):
        """Raw family peak, using size buckets when available and only measured runs."""
        family = dict(sig, task_shape=None)
        values, _ = self.lookup(family)
        if not values:
            count = max(1, int(self.settings.get("history_n", 100)))
            values = self.few(family)[-count:]
        return percentile(values, 0.90)

    def vitest_family_p90s(self, sig):
        """Use enough samples of this repo, class, family, size and actual worker cap."""
        size = sig.get("size")
        by_workers = self.vitest_by_workers.get((sig.get("repo"), sig.get("class"), sig.get("family"), size), {})
        minimum = max(1, int(self.settings.get("min_samples", 5)), int(self.settings.get("size_min_samples", 10)))
        count = max(minimum, int(self.settings.get("history_n", 100)))
        return {str(workers): percentile(peaks[-count:], 0.90)
                for workers, peaks in by_workers.items() if len(peaks) >= minimum}

    def table(self, minimum=1):
        out = []
        for key, values in self.fine.items():
            if len(values) >= minimum:
                out.append({"repo": key[0], "class": key[1], "family": key[2], "n": len(values),
                            "p50": round(percentile(values, 0.5), 2), "p90": round(percentile(values, 0.9), 2),
                            "max": round(max(values), 2)})
        return sorted(out, key=lambda item: -item["n"])


def class_default(kind, settings):
    defaults = settings.get("class_defaults") or CLASS_DEFAULTS
    return float(defaults.get(kind, CLASS_DEFAULTS.get(kind, DEFAULTS[kind].cpu if kind in DEFAULTS else 3.0)))


def reserve(history, sig, kind, command, settings, declared=None, slot_cpus=None, cores=10):
    """-> (cpus, source, samples). max(declared, p90 peak + margin) for a known signature, else the conservative
    class default with the fan-out floor (slot cpus of a runner that spawns workers). Floored and capped to cores."""
    floor = float(settings.get("floor_cpus", 0.5))
    margin = float(settings.get("margin_cpus", 0.25) or 0)
    values, source = history.lookup(sig) if history is not None else ([], "class-default")
    if values:
        estimate = percentile(values, float(settings.get("percentile", 0.9))) + margin
        kind_floor = positive((settings.get("kind_floor") or {}).get(kind))
        if kind_floor is not None and estimate < kind_floor:
            estimate, source = kind_floor, source + "+kind-floor"
    else:
        estimate = class_default(kind, settings)
        if slot_cpus and FANOUT_RX.search(command or ""):
            estimate = max(estimate, float(slot_cpus))
            source = "class-default+fanout"
        few = history.few(sig) if history is not None and hasattr(history, "few") else []
        if few:
            cap = max(few) + margin
            if cap < estimate:
                estimate, source = cap, source + "+history-cap"
            values = few
    declared_value = positive(declared)
    if declared_value:
        estimate = max(estimate, declared_value)
    cpus = max(floor, min(float(cores), round(estimate, 4)))
    return cpus, source, len(values)


def reservation_note(peak, live):
    return "peak reservation %.2f CPUs (%s, %d samples, enforce%s) next to live %s" % (
        peak["cpus"], peak["source"], peak["samples"], ", tiny" if peak["tiny"] else "",
        "%.2f" % live if live is not None else "none")


# ---------------------------------------------------------------- job flags
def is_tiny(command, cpus, settings):
    tiny = settings.get("tiny") or {}
    if cpus is not None and cpus <= float(tiny.get("max_cpus", 1.0)):
        return True
    return any(re.search(pattern, command or "") for pattern in tiny.get("patterns") or [])


def run_history(history, task, command):
    """Run seconds of this job's own history, oldest first. The same rows as History.estimate (successful
    runs of this task and command shape, else of this command shape; the newest 100). History.estimate reports
    the p75 of these values; the short rule needs their p90, so it is computed here from the same rows."""
    shape = command_shape(command or "")
    rows = history.by_task_shape.get((task, shape), []) or history.by_shape.get(shape, [])
    values = []
    for row in rows[-100:]:
        value = positive(row.get("duration_s", row.get("run_s")))
        if value is not None and value > 0:
            values.append(value)
    return values


def short_info(history, task, command, peak, settings, unknown_ok=False):
    """-> (short, p90 run seconds or None, samples). peak: the job's peak_job_info. A job with too
    little history, a long history, a CPU ask over short.max_cpus or a tiny job (it has its own lane) is not
    short. Never raises."""
    try:
        short = settings.get("short") or {}
        values = run_history(history, task, command) if history is not None else []
        p90 = percentile(values, 0.9) if values else None
        minimum = max(1, int(short.get("min_samples", 5)))
        max_run = positive(short.get("max_run_s", 60))
        max_cpus = positive(short.get("max_cpus", 3.5))
        cpus = positive((peak or {}).get("cpus"))
        small = (cpus is not None and max_cpus is not None and cpus <= max_cpus
                 and not (peak or {}).get("tiny"))
        ok = small and len(values) >= minimum and p90 is not None and max_run is not None and p90 <= max_run
        if not ok and small and short.get("unknown") is True and unknown_ok and len(values) < minimum \
                and max_run is not None and all(value <= max_run for value in values):
            # short.unknown: a job with too little history to judge (and no run over max_run_s) may
            # use the lane too. Measured: 55 % of the short jobs that ask over 1 CPU have fewer than 5
            # runs of history, and 85 % of the jobs with no history run under 60 s. It holds its short slot for its
            # whole run, so a job that turns out long closes one slot of the lane and nothing else. The caller
            # sets unknown_ok false for suites and browser jobs. The p90 is None for such a job.
            return True, None, len(values)
        return bool(ok), p90, len(values)
    except Exception:
        return False, None, 0


# ---------------------------------------------------------------- runner caps
def worker_cap(cpus, cores):
    return max(1, min(int(cores or 10), int(math.ceil(float(cpus or 1)))))


def vitest_host_workers(mem_gb):
    ram = positive(mem_gb)
    if not ram:
        return VITEST_WORKERS
    return max(VITEST_WORKERS, min(VITEST_HOST_WORKERS_MAX, int(ram // VITEST_GB_PER_WORKER)))


def apply_runner_caps(argv, shell, command, env, cpus, cores, repo=None, host=None, gate=False, mem_gb=None):
    """-> (argv, env, notes). Caps the fan-out of known runners to the reservation so real use matches it. Never
    lowers an explicit user cap, never edits shell strings. vitest: VITEST_MAX_THREADS/FORKS (CLI --maxWorkers,
    set by the runner from the slot cpus, still wins; the slot is capped by the caller). node --test: argv
    --test-concurrency. pytest-xdist: PYTEST_XDIST_AUTO_NUM_WORKERS. go: GOMAXPROCS. cargo: CARGO_BUILD_JOBS."""
    workers = worker_cap(cpus, cores)
    env = dict(env or {})
    argv = list(argv or [])
    notes = []
    text = command or " ".join(argv)
    def setdefault(name, value):
        if name not in env:
            env[name] = str(value)
            notes.append("%s=%s" % (name, value))
    if re.search(r"(^|[\s/;&|(])vitest(\s|$)|npm (test|t|run test)|\bvitest\b", text):
        setdefault("VITEST_MAX_THREADS", workers)
        setdefault("VITEST_MAX_FORKS", workers)
    # vitest 4 reads only VITEST_MAX_WORKERS, and it overrides an
    # explicit --maxWorkers. VITEST_CAPPED_PROJECT gets it for its jobs (this function is not used for provider leases or
    # GitHub runner jobs). Another project gets no value. A lower value that the caller set stays.
    # It applies to EVERY job of the project, not only to a command that names vitest: a script that starts vitest
    # itself (a gate script, a batch runner) would otherwise get no value, and such jobs held 11 to 15.5 GB (real
    # footprint) on the 16 GB minis. The variable does nothing in
    # a job that starts no vitest. Not for a GitHub runner job (`./runner.sh ...`).
    try:
        limit = None
        capped = site_config.enrolled().get(VITEST_CAPPED_PROJECT)
        if repo and capped and repo == capped["github"].replace("/", "__"):
            limit = vitest_host_workers(mem_gb)
            # A gate-lane job gets its CPU charge rounded down as workers, within VITEST_GATE_WORKERS. A light
            # gate (`vitest run <changed tests>`) with 1 worker ran 663 s at 14 % CPU.
            if gate and host:
                low, high = VITEST_GATE_WORKERS
                limit = max(low, min(high, max(1, int(math.floor(float(cpus or 1))))))
        if (isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1
                and not re.match(r"\s*(?:\./)?runner\.sh(?:\s|$)", text)):
            own = env.get("VITEST_MAX_WORKERS")
            if not (str(own or "").isdigit() and 1 <= int(own) <= limit):
                env["VITEST_MAX_WORKERS"] = str(limit)
                notes.append("VITEST_MAX_WORKERS=%d" % limit)
            # The two older names follow the project's cap, so the line that heavy prints has one
            # number. Builders read "VITEST_MAX_THREADS=4, VITEST_MAX_FORKS=4, VITEST_MAX_WORKERS=1" as
            # "heavy gave 4 workers" (vitest 4 reads only VITEST_MAX_WORKERS).
            for old in ("VITEST_MAX_THREADS", "VITEST_MAX_FORKS"):
                if any(note.startswith(old + "=") for note in notes) and int(env.get("VITEST_MAX_WORKERS", limit)) < int(env[old]):
                    env[old] = env["VITEST_MAX_WORKERS"]
                    notes[:] = [note if not note.startswith(old + "=") else "%s=%s" % (old, env[old]) for note in notes]
    except (TypeError, ValueError, AttributeError):
        pass
    for pool in ("THREADS", "FORKS", "WORKERS"):
        maximum, minimum = "VITEST_MAX_" + pool, "VITEST_MIN_" + pool
        if any(note.startswith(maximum + "=") for note in notes):
            try:
                supplied = int(env[minimum])
            except (KeyError, TypeError, ValueError):
                env[minimum] = "1"
            else:
                if supplied > int(env[maximum]):
                    env[minimum] = env[maximum]
    # An agent's verify-local.py runs min(8, cores) test shards at one time, whatever its CPU
    # reservation (5.9 CPUs), and each shard starts helper processes: 44 Python processes and load1 27 to 53 on a
    # mini. Above load1 15 a mini starts no new job, so one such job closed the mini to gates for its 20 minutes.
    # The scripts read the agent_env.test_parts variable; a value of the caller stays.
    if re.search(r"(^|[\s/;&|(])(verify-local|test-shards)\.py(\s|$)", text):
        setdefault(site_config.get("agent_env.test_parts"), max(1, min(workers, AGENT_TEST_PARTS_MAX)))
    if re.search(r"(^|[\s/;&|(])pytest(\s|$)|-m pytest\b", text):
        setdefault("PYTEST_XDIST_AUTO_NUM_WORKERS", workers)
    if re.search(r"(^|[\s;&|(])go (test|build|vet)\b", text):
        setdefault("GOMAXPROCS", workers)
    if re.search(r"(^|[\s;&|(])cargo (test|build|check|clippy)\b", text):
        setdefault("CARGO_BUILD_JOBS", workers)
    if not shell and len(argv) >= 2 and os.path.basename(argv[0]) in ("node", "nodejs") and "--test" in argv \
            and not any(a.startswith("--test-concurrency") for a in argv):
        index = argv.index("--test")
        argv.insert(index + 1, "--test-concurrency=%d" % workers)
        notes.append("--test-concurrency=%d" % workers)
    return argv, env, notes

