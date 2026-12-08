"""agent_inplace: work on the agents' home host runs in place at heavy's entry.

A check that an agent starts while it works runs where the agent is, in its own tree, as typed, with no queue, no
copy and no limit. router/agent_run.py only records it. Gates, batches, bisect, revert, release, hotfix and
probes stay on heavy and the queue.

heavy._main calls enter() once, after its own lane rules and before the queue. decide() is pure: it reads only
the Call that facts() builds, so tools/inplace_24h.py can ask the same question of old jobs.log rows.

- untouched: outside the home host's agent work (routing.json agent_work ci_lanes). heavy keeps the existing route.
- routed: work that needs a routed job. heavy prints one reason for each routed call on the home host.
- refused: work that needs a routed job of a kind routing.json agent_work remote_for leaves out. heavy stops.
- in-place: everything else. heavy runs the command here under agent_run and never returns.

Switch: on for every project. OFF_FILE (`agent-in-place-off` beside the projects file) holds one name per line:
`all` turns the whole path off at the next call; a project name keeps only that project routed. `#` starts a
comment. A file that exists but cannot be read counts as `all`.
"""
import fcntl
import fnmatch
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache

import fleet_config
import node_need

UNTOUCHED, ROUTED, IN_PLACE, REFUSED = "untouched", "routed", "in-place", "refused"
NODE_ROOT = "/opt/node"                         # the Node releases of the agents' home host that its agents can run
CHECKS = 8                  # agent checks that usually run at once on the agents' home host (first hour: peak 20)
VITEST_WORKERS = 3          # in-place vitest default on the agents' home host (measured: ROLLOUT, F12)
INPLACE_MEMORY_GIB = 22     # Node heap of an in-place run: this x 768 MiB, unless the agent set its own
PORTS = (30000, 32760, 20)  # in-place port ranges: below Linux's ephemeral ports, apart from the runners' 21000-29999
DEPENDENCY_KEYS = ("dependencies", "devDependencies", "optionalDependencies")
LOCK_FILES = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb")
FOLDER_FLAGS = frozenset(("-C", "--prefix", "--dir", "--cwd", "--directory", "cd"))   # flags that name a run folder
NPM_RETRY = (("npm_config_fetch_retries", "5"), ("npm_config_fetch_retry_mintimeout", "20000"),
             ("npm_config_fetch_retry_maxtimeout", "120000"), ("npm_config_maxsockets", "8"))
OFF_NAME = "agent-in-place-off"
ALL = "all"
LANDING_KINDS = frozenset(("gate", "preland", "hotfix", "release"))
LANDING_PRIORITY = frozenset(("preland", "main-tip", "release"))
BATCH_TIP = "-batch-tip-"                       # a land tool's batch-tip task (<project>-batch-tip-<n>): the merge path
GATE_FLAGS = frozenset(("--single-attempt", "--healthy-host", "--gate-wait-seconds"))
JOB_MARKERS = ("HEAVY_JOB", "HEAVY_NESTED_PARENT")
FLAG_MARKERS = (("COMPUTE_LOCAL", "1"), ("GITHUB_ACTIONS", "true"))
# Flags that ask for another place or another tree. A host flag that names the agent's own host is no request.
ELSEWHERE = {
    "--strict-host": ("host", "--strict-host asks for one host"),
    "--grant": ("host", "--grant redeems a placement on another host"),
    "--remote-ref": ("copy", "--remote-ref asks for a clean copy of a commit"),
    "--input": ("copy", "--input belongs to a --remote-ref copy"),
    "--proof": ("copy", "--proof asks for a proof run in a managed copy"),
    "--proof-fresh": ("copy", "--proof-fresh asks for a proof run in a managed copy"),
    "--proof-max-age": ("copy", "--proof-max-age asks for a proof run in a managed copy"),
    "--services": ("copy", "--services asks for service containers on a Docker host"),
}
VALUED = frozenset(("--host", "--avoid-host", "--os", "--queue-deadline", "--retry-infra", "--class", "--kind",
                    "--task", "--needs", "--requires", "--hold", "--grant", "--ref",
                    "--git-base", "--remote-ref", "--input", "--lane", "--long", "--proof-max-age", "--services",
                    "--pull", "-e", "--gate-wait-seconds"))
CAPABILITY_CHECK_TIMEOUT = 0.25


class CapabilityCheck(Enum):
    PRESENT = "present"
    ABSENT = "absent"
    FAILED = "failed"


@dataclass(frozen=True)
class Call:
    """What heavy knows about one call when its lane is final."""
    lane: str                                   # the queue lane heavy gave the job
    home: bool                                  # the caller is the agents' home host
    marker: str = None                          # a job, CI or land-tool environment marker
    priority: str = ""                          # COMPUTE_PRIORITY
    kind: str = None
    task: str = ""
    landing_task: bool = False                  # land-dry, builder or author preflight, the PR gate
    land_tool: bool = False                     # an ancestor is a land or batch tool
    kit: bool = False                           # the local agent's kit runner
    probe: bool = False                         # --probe-run or HEAVY_PROBE_RUN=1: a capability probe is CI
    options: tuple = ()                         # heavy's own words before the command, as typed
    ignored_placement: frozenset = frozenset()
    env: dict = field(default_factory=dict)     # COMPUTE_* placement variables of the caller
    os: str = None                              # the platform the job needs (flag, variable or config rule)
    os_asked: bool = False                      # the caller named it (--os, COMPUTE_OS)
    host_os: str = "linux"
    needs: frozenset = frozenset()
    missing_tools: tuple = ()                   # routing.json tool_requirements the command names and PATH lacks here
    host_roles: frozenset = frozenset()
    capability_checks: dict[str, CapabilityCheck] = field(default_factory=dict)
    home_name: str = ""
    project: str = None
    off: frozenset = frozenset()                # OFF_FILE names
    private_path: str = None                    # a path the command names that exists only on this host, for this user
    ci_lanes: frozenset = fleet_config.AGENT_WORK["ci_lanes"]
    remote_for: frozenset = fleet_config.AGENT_WORK["remote_for"]


def option_values(options, ignored=()):
    """{flag: [values]} of heavy's own words."""
    out, words = {}, list(options)
    while words:
        word = words.pop(0)
        if word == "--":
            break
        if word.startswith("-"):
            value = words.pop(0) if word in VALUED and words else None
            if word not in ignored:
                out.setdefault(word, []).append(value)
    return out


def landing(call):
    """Not agent work: the reason, or None."""
    if ALL in call.off:
        return "the in-place path is off (%s)" % OFF_NAME
    if not call.home:
        return "not the agents' home host"
    if call.marker:
        return "inside " + call.marker
    if call.probe:
        return "a probe run"
    if call.lane in call.ci_lanes:
        return "the %s lane" % call.lane
    if call.priority in LANDING_PRIORITY or call.kind in LANDING_KINDS:
        return "a landing mark"
    if call.land_tool or call.landing_task or call.kit:
        return "a landing tool"
    if GATE_FLAGS & set(option_values(call.options)):
        return "a gate option"
    return None


def elsewhere(call):
    """Agent work that must route: (kind, reason) with kind one of fleet_config.AGENT_WORK remote_for, or None."""
    words = option_values(call.options, call.ignored_placement)
    if not call.private_path:
        available = (call.host_roles - call.capability_checks.keys()) | {
            need for need, result in call.capability_checks.items() if result == CapabilityCheck.PRESENT}
        missing = sorted(call.needs - available)
        if missing:
            reason = "needs %s; %s does not have it" % (",".join(missing), call.home_name)
            if any(call.capability_checks.get(need) == CapabilityCheck.FAILED for need in missing):
                reason += " (check failed)"
            return "capability", reason
        if call.missing_tools:
            return "capability", "needs %s; %s has no such tool on PATH" % (",".join(call.missing_tools), call.home_name)
    if call.os and call.os != call.host_os:
        return "os", ("asks for --os %s" % call.os if call.os_asked else "routing.json command_platforms needs %s"
                      % call.os) + "; %s is %s" % (call.home_name, call.host_os)
    for host in words.get("--host", ()):
        if host != call.home_name:
            return "host", "--host %s asks for another host" % host
    avoid = set(words.get("--avoid-host", ())) | {h.strip() for name in ("COMPUTE_AVOID_HOSTS", "COMPUTE_AVOID_HOST")
                                                  for h in call.env.get(name, "").split(",")}
    if call.home_name in avoid:
        return "host", "it avoids %s" % call.home_name
    for flag, kind_reason in ELSEWHERE.items():
        if flag in words:
            return kind_reason
    if call.env.get("COMPUTE_STRICT_HOST") == "1" and "COMPUTE_STRICT_HOST" not in call.ignored_placement:
        return "host", "COMPUTE_STRICT_HOST asks for one host"
    return None


def decide(call):
    """-> (UNTOUCHED | ROUTED | REFUSED | IN_PLACE, reason)."""
    reason = landing(call)
    if reason:
        return UNTOUCHED, reason
    route = elsewhere(call)
    if route:
        kind, reason = route
        if kind in call.remote_for:
            return ROUTED, reason
        return REFUSED, "%s; routing.json agent_work.remote_for does not name %s" % (reason, kind)
    if call.private_path:
        return IN_PLACE, "the command reads %s, which exists only here" % call.private_path
    if call.project and call.project in call.off:
        return ROUTED, "project %s opts out (%s)" % (call.project, OFF_NAME)
    return IN_PLACE, "agent work"


# ---------------------------------------------------------------- what heavy knows
def off_path():
    import agent_run
    return os.path.join(os.path.dirname(agent_run.projects_path()), OFF_NAME)


def read_off(path=None):
    try:
        with open(path or off_path()) as stream:
            lines = stream.read().splitlines()
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeDecodeError):
        return frozenset((ALL,))
    return frozenset(name for name in (line.split("#", 1)[0].strip() for line in lines) if name)


def marker_of(env, native_env):
    for key in JOB_MARKERS:
        if key == "HEAVY_JOB" and env.get(key) and env.get(key) == env.get("HEAVY_INPLACE"):
            continue                                 # a heavy call inside an in-place run is the agent's own work
        if env.get(key):
            return key
    for key, value in FLAG_MARKERS:
        if env.get(key) == value:
            return "%s=%s" % (key, value)
    return next((key for key in native_env if not key.startswith("_") and env.get(key)), None)


@lru_cache(maxsize=None)
def local_capability_check(command):
    try:
        status = subprocess.run(["/bin/sh", "-c", command], timeout=CAPABILITY_CHECK_TIMEOUT,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    except (OSError, ValueError, subprocess.SubprocessError):
        return CapabilityCheck.FAILED
    return {0: CapabilityCheck.PRESENT, 1: CapabilityCheck.ABSENT}.get(status, CapabilityCheck.FAILED)


def local_capability_checks(probes, needs):
    """Check host-wide requirements. Repo gates, probes gated by a host role and the node need (tree_node_check)
    belong elsewhere."""
    return {need: local_capability_check(spec["cmd"]) for name, spec in probes.items()
            if not name.startswith("gate_") and "node_pin" not in spec
            and not any(spec.get(key) for key in ("repos", "classes", "match_repos", "match_any", "host_role"))
            for need in needs.intersection(spec.get("requires_any") or ())}


def facts(h, cfg, options, job, shims, project=None):
    """The Call of this heavy process. h: the heavy module; job: the values heavy has when its lane is final;
    shims: config/agent-shims.json as agent_shim reads it."""
    env = os.environ
    gate_env = job.get("gate_env", env)
    marks = set(shims.get("native_env") or ()) | set(h.PRIORITY_MARKERS)
    placement_env = {k: str(v) for k, v in env.items() if k.startswith("COMPUTE_")}
    home = h.AGENT_HOME_HOST
    caller = ((cfg.get("callers") or {}).get("hosts") or {}).get(home) or {}
    machine = (cfg.get("machines") or {}).get(home) or {}
    task = str(job.get("task") or "")
    policy = fleet_config.agent_work(cfg)
    call = Call(
        lane=job["lane"],
        home=sys.platform.startswith("linux") and h.caller_name(cfg) == home,
        marker=marker_of(gate_env, sorted(marks)) or ("HEAVY_GATE_REPO" if h.gate_repo(gate_env) else None),
        priority=str(gate_env.get("COMPUTE_PRIORITY") or "").strip().lower(), kind=job.get("kind"), task=task,
        landing_task=(task.startswith("cr-pr-gate-") or BATCH_TIP in task
                      or h.land_dry_policy.matches({"task": task}, cfg)),
        land_tool=bool(job.get("land")), kit=bool(job.get("kit")), probe=bool(job.get("probe")), options=tuple(options),
        ignored_placement=frozenset(job.get("ignored", ())) & {"--host", "--strict-host", "COMPUTE_STRICT_HOST"},
        env=placement_env,
        os=job.get("os"), os_asked="--os" in options or bool(env.get("COMPUTE_OS")),
        host_os="linux" if sys.platform.startswith("linux") else sys.platform,
        needs=frozenset(h.infer_capability_requirements(job.get("cmd") or "", None, False, job.get("needs") or ())),
        missing_tools=tuple(t for t in h.required_tools(job.get("cmd") or "", cfg) if not shutil.which(t)),
        host_roles=frozenset(caller.get("roles", machine.get("roles")) or ()),
        home_name=home, off=read_off(), project=(project or {}).get("name"),
        private_path=h.caller_paths.first_local_path(list(job.get("args") or ()), job.get("shell"), os.getcwd(),
                                                     job.get("tree") or os.getcwd(), private_roots=(h.REAL_HOME, h.DATA)),
        ci_lanes=policy["ci_lanes"], remote_for=policy["remote_for"])
    if call.needs and not call.private_path and not landing(call):
        checks = local_capability_checks(h.capability_probes(cfg), call.needs)
        if node := tree_node_check(h, cfg, job, call.needs):
            call, checks["node"] = replace(call, needs=call.needs | {"node"}), node
        call = replace(call, capability_checks=checks)
    return call


def tree_node_check(h, cfg, job, needs):
    """The in-place check of the node need, or None when the job has none. PRESENT when NODE_ROOT has node and npm
    of the tree's exact release (node_bin, the release the run gets); starting them would not fit
    CAPABILITY_CHECK_TIMEOUT, and routed jobs run the full node@<pin> probe. A refused tree is ABSENT: heavy then
    routes the call and names the refusal."""
    try:
        tree = job.get("tree") or os.getcwd()
        pin = node_need.need(needs, node_need.declared(tree, os.getcwd(), None, strict=True))
    except node_need.NodePinError:
        return CapabilityCheck.ABSENT
    return pin and (CapabilityCheck.PRESENT if node_bin(pin) else CapabilityCheck.ABSENT)


def run_folders(cwd, args, shell):
    """cwd and each folder the command names with -C, --prefix, --dir, --cwd, --directory or cd (npm, pnpm, yarn,
    make, a shell's cd): the folders whose packages the command can use."""
    try:
        words = list(shlex.shlex(args[0], posix=True, punctuation_chars=True)) if shell and args else list(args)
    except ValueError:
        words = []
    folders = [cwd]
    for word, value in zip(words, words[1:] + [None]):
        flag, _, inline = word.partition("=")
        if flag in FOLDER_FLAGS and (inline or value):
            folders.append(os.path.normpath(os.path.join(cwd, inline or value)))
    return [folder for folder in dict.fromkeys(folders) if os.path.isdir(folder)]


def read_package(folder):
    """package.json of folder as a dict; None without one (a broken one reads as {})."""
    try:
        with open(os.path.join(folder, "package.json")) as stream:
            package = json.load(stream)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return package if isinstance(package, dict) else {}


def workspace_patterns(folder, package):
    """The workspace globs of folder: package.json workspaces (a list or {packages}) and pnpm-workspace.yaml."""
    found = package.get("workspaces") or []
    found = list(found.get("packages") or []) if isinstance(found, dict) else list(found)
    try:
        with open(os.path.join(folder, "pnpm-workspace.yaml")) as stream:
            lines = stream.read().splitlines()
    except OSError:
        lines = []
    inside = False
    for line in lines:
        if line and not line[0].isspace():
            inside = line.split("#", 1)[0].strip() == "packages:"
        elif inside and line.strip().startswith("- "):
            found.append(line.strip()[2:].strip().strip("'\""))
    return [pattern for pattern in found if isinstance(pattern, str) and not pattern.startswith("!")]


def covers(root, package, folder):
    """root's workspaces name folder."""
    parts = os.path.relpath(folder, root).split(os.sep)
    for pattern in workspace_patterns(root, package):
        globs = [g for g in pattern.strip().removeprefix("./").strip("/").split("/") if g]
        if "**" in globs:
            if fnmatch.fnmatch("/".join(parts), "/".join(globs).replace("**/", "*").replace("**", "*")):
                return True
        elif len(globs) == len(parts) and all(fnmatch.fnmatch(p, g) for p, g in zip(parts, globs)):
            return True
    return False


def installs(folder, package):
    """An install in folder writes a node_modules there: it declares dependencies or workspaces."""
    return any(package.get(key) for key in DEPENDENCY_KEYS + ("workspaces",)) or os.path.isfile(
        os.path.join(folder, "pnpm-workspace.yaml"))


def has_lock(folder):
    return any(os.path.isfile(os.path.join(folder, name)) for name in LOCK_FILES)


def owner_missing(folder, tree):
    """The node_modules that the package folder belongs to needs and lacks. The nearest package.json that declares
    dependencies is the package. With a lock file of its own, only its own node_modules serves it. Without one, an
    ancestor's node_modules serves it only when that ancestor's workspaces cover it; with none, it is unsure: its
    own node_modules is the one named."""
    member = None
    while True:
        package = read_package(folder)
        if package is not None:
            if member is None and installs(folder, package):
                if os.path.isdir(os.path.join(folder, "node_modules")):
                    return None
                if has_lock(folder):
                    return os.path.join(folder, "node_modules")
                member = folder
            elif member is not None and covers(folder, package, member):
                return None if os.path.isdir(os.path.join(folder, "node_modules")) else os.path.join(folder, "node_modules")
        if folder == tree or os.path.dirname(folder) == folder or not folder.startswith(tree + os.sep):
            return member and os.path.join(member, "node_modules")
        folder = os.path.dirname(folder)


def units_missing(folder):
    """The node_modules of the first install unit at or below folder that lacks it. An install unit is a folder with
    a tracked lock file, as cheap-worktree installs it; a command can reach it (make -C, npm run, cd in a script)."""
    try:
        listed = subprocess.run(["git", "-C", folder, "ls-files", "-z", "--"] + [":(glob)**/" + name for name in LOCK_FILES],
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode:
        return None
    for unit in sorted({os.path.dirname(os.path.join(folder, path.decode()))
                        for path in listed.stdout.split(b"\0") if path}):
        package = read_package(unit)
        if package is not None and installs(unit, package) and not os.path.isdir(os.path.join(unit, "node_modules")):
            return os.path.join(unit, "node_modules")
    return None


def missing_node_modules(folders, tree):
    """The first needed node_modules that is missing, relative to the tree. Use just its name outside the tree."""
    tree = os.path.realpath(tree)
    for folder in folders:
        folder = os.path.realpath(folder)
        missing = owner_missing(folder, tree) or units_missing(folder)
        if missing:
            return os.path.relpath(missing, tree) if os.path.commonpath((missing, tree)) == tree else "node_modules"
    return None


_ports = []


def port_range(data, band=PORTS):
    """-> (base, count) of a port range no other in-place run holds, as a routed job gets one from its runner. A lock
    file per range under data/ports; this process (the watcher) holds it until the run ends. None: none free."""
    first, last, count = band
    folder = os.path.join(data, "ports")
    os.makedirs(folder, exist_ok=True)
    for base in range(first, last, count):
        handle = open(os.path.join(folder, "%d.lock" % base), "a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            continue
        try:
            for port in (base, base + count - 1):
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", port))
        except OSError:
            handle.close()
            continue
        _ports.append(handle)
        return base, count
    return None


def node_bin(spec):
    """The bin folder of the newest NODE_ROOT release that fits spec, or None. An LTS label needs the release index
    from the network; it gets None and the agent's own Node."""
    if not spec or spec.startswith("lts"):
        return None
    from remote.cr_remote import installed_node_versions, matching_node_version
    version = matching_node_version(spec, installed_node_versions(NODE_ROOT, ("node", "npm")))
    return os.path.join(NODE_ROOT, "v" + version, "bin") if version else None


def contract(h, cfg, job, argv, node_bin):
    """-> (environment, argv) that a routed command gets from its runner and an in-place run gets too, as defaults
    the agent's own environment overrides (cr_remote: HEAVY_JOB, HEAVY_HOST, HUSKY, the npm settings, HEAVY_CPUS,
    HEAVY_NODE_BIN; heavy: the runner caps such as VITEST_MAX_THREADS; the runner: vitest --maxWorkers). Not
    copied: the job-private TMPDIR, GH_CONFIG_DIR, npm cache and browser cache of a job copy. HEAVY_CPUS is the
    host's cores over CHECKS and VITEST_MAX_WORKERS is VITEST_WORKERS: hints for the runners' parallelism, no limit.
    HEAVY_PORT_BASE/COUNT: a range of its own (port_range). NODE_OPTIONS: INPLACE_MEMORY_GIB x 768 MiB. The project's
    Node goes first on PATH even when the agent set its own PATH (enter)."""
    from remote.cr_remote import inject_workers
    from remote.node_heap import default_node_heap
    import agent_run
    cores = os.cpu_count() or CHECKS
    cpus = max(1, cores // CHECKS)
    env = dict(NPM_RETRY, HEAVY_JOB=job.get("job") or "in-place", HEAVY_HOST=h.AGENT_HOME_HOST, HUSKY="0",
               npm_config_update_notifier="false", PLAYWRIGHT_SKIP_BROWSER_GC="1", GIT_TERMINAL_PROMPT="0",
               HEAVY_CPUS=str(cpus))
    env["HEAVY_INPLACE"] = env["HEAVY_JOB"]
    if node_bin:
        env["HEAVY_NODE_BIN"], env["HEAVY_NODE"] = node_bin, os.path.basename(os.path.dirname(node_bin))[1:]
    env = {k: v for k, v in env.items() if k not in os.environ}
    tree = job.get("tree") or os.getcwd()
    argv, capped, _ = h.peak_admission.apply_runner_caps(
        argv, job.get("shell"), job.get("cmd"), dict(os.environ, **env), cpus, cores,
        repo=h.job_repo_key(tree), host=h.AGENT_HOME_HOST)
    heap = dict(os.environ)
    default_node_heap(heap, INPLACE_MEMORY_GIB)   # only when the agent set none
    ports = port_range(agent_run.DATA)
    more = dict(capped, VITEST_MAX_WORKERS=str(VITEST_WORKERS), NODE_OPTIONS=heap.get("NODE_OPTIONS"),
                HEAVY_PORT_BASE=ports and str(ports[0]), HEAVY_PORT_COUNT=ports and str(ports[1]))
    env.update({k: v for k, v in more.items() if v and k not in os.environ})
    return env, inject_workers(argv, os.getcwd(), cpus, job.get("shell"))


def managed_worktree(tree):
    from agent_run import git_dirs

    try:
        own, common = git_dirs(tree)
    except (OSError, IndexError, UnicodeError):
        return False
    return own != common and os.path.isfile(os.path.join(own, "cheap-worktree"))


def prepare_node_modules(h, node_path, tree, folders):
    """Fill the tree's node_modules from the shared install that routed copies use (cheap-worktree --deps-into,
    the same lock-file key), with the project's Node first. -> True when the run folders have what they need now."""
    path = (node_path + os.pathsep if node_path else "") + os.environ.get("PATH", "")
    try:
        done = subprocess.run([h.CHEAP_WORKTREE, "--deps-into", tree], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, env=dict(os.environ, PATH=path), timeout=1500)
    except (OSError, subprocess.SubprocessError) as error:
        sys.stderr.write("[heavy] node_modules not prepared here: %r\n" % (error,))
        return False
    return done.returncode == 0 and not missing_node_modules(folders, tree)


def routed_fields(attempt):
    reason = attempt.get("routed_reason")
    return {"routed_reason": reason} if reason else {}


def finish_ref(h):
    try:
        h.ref_job_copy_pulls()
    finally:
        h.ref_release_checkout()


def judge(h, cfg, args, options, job, shims):
    """-> (Call, project, where, reason) of this heavy call. shims: config/agent-shims.json as agent_shim reads it."""
    import agent_run
    project = agent_run.project_of(job["root"]) if job.get("root") else None
    call = facts(h, cfg, options, dict(job, args=args), shims, project)
    return (call, project) + decide(call)


def preview(h, cfg, args, options, job):
    """`heavy where`: the reason when the real call would run in place, else None."""
    try:
        import agent_shim
        _, _, where, reason = judge(h, cfg, args, options, job, agent_shim.load_config())
    except Exception:                                # the real call routes on a fault too
        return None
    return reason if where == IN_PLACE else None


def enter(h, cfg, args, options, job):
    """Run an agent's call here and never return, or return so that heavy routes it as before. A retry of a routed
    job (another attempt, a memory-cap or slow-host retry, an SSH replay) stays routed: the first decision holds."""
    attempt = getattr(h, "_INFRA_ATTEMPT", {})
    if attempt.get("index") or any(attempt.get(k) for k in ("memory_cap_retry", "slow_host_retried", "ssh_retry")):
        return
    attempt.pop("routed_reason", None)
    try:
        import agent_run
        import agent_shim
    except ImportError:
        if sys.platform.startswith("linux") and h.caller_name(cfg) == h.AGENT_HOME_HOST:
            reason = "the in-place runner is unavailable"
            attempt["routed_reason"] = reason
            sys.stderr.write("[heavy] routed, not in place: %s\n" % reason)
        return
    try:
        call, project, where, reason = judge(h, cfg, args, options, job, agent_shim.load_config())
    except Exception as error:                       # a fault here must never stop a job: route it as before
        reason = "in-place check skipped: %s" % type(error).__name__
        attempt["routed_reason"] = reason
        sys.stderr.write("[heavy] %s\n" % reason)
        return
    if where == REFUSED:
        raise SystemExit("[heavy] refused, not in place: " + reason)
    if where != IN_PLACE:
        attempt["routed_reason"] = reason
        if call.home:
            sys.stderr.write("[heavy] routed, not in place: %s\n" % reason)
        return
    flags = option_values(options)
    held = h._REF_JOB.get("checkout")
    node_path = None
    try:
        tree = job.get("tree")
        node = node_need.declared(tree, os.getcwd(), None) if tree else None
        node_path = node_bin(node)
        can_prepare = not node or node_path or node.startswith("lts")
        if tree and can_prepare and not call.private_path and "--no-install" not in flags:
            folders = run_folders(os.getcwd(), list(args), job.get("shell"))
            missing = missing_node_modules(folders, tree)
            if missing:
                managed = (held is not None and held["path"] == tree) or managed_worktree(tree)
                prepared = managed and prepare_node_modules(h, node_path, tree, folders)
                setup = "node_modules prepared from the shared install" if prepared else "%s missing here" % missing
                reason = "%s; %s" % (setup, reason)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.stderr.write("[heavy] in-place dependency setup skipped: %r\n" % (error,))
    if held:
        facts_ = h._REF_JOB.get("facts") or {}
        os.environ.update(HEAVY_COMMIT=facts_.get("commit") or "", HEAVY_TREE=facts_.get("tree") or "")
        reason = "a local copy of %s" % (facts_.get("commit") or "")[:12]
    os.environ.update(value.split("=", 1) for value in flags.get("-e", ()) if value and "=" in value)
    os.environ["HEAVY_SHIM"] = "off"                 # the shims inside the run start the real tools
    if node_path:                                   # the project's Node first, as a routed job gets it
        os.environ["PATH"] = node_path + os.pathsep + os.environ.get("PATH", "")
    try:
        env, args = contract(h, cfg, job, list(args), node_path)
        os.environ.update(env)
    except Exception as error:                       # the defaults are hints; the run starts without them
        sys.stderr.write("[heavy] in-place defaults skipped: %r\n" % (error,))
    argv = ["/bin/bash", "-c", args[0]] if job.get("shell") else list(args)     # as the runners run it
    nested = agent_run.in_run()                      # inside another in-place run: already counted there
    if not nested:
        sys.stderr.write("[heavy] in place: %s; runs here in %s (off switch: %s)\n" % (reason, os.getcwd(), off_path()))
    sys.stdout.flush()
    sys.stderr.flush()
    if nested and not held:
        sys.exit(agent_run.main(["agent-run", "--"] + argv))
    agent_run.run(argv, via="heavy", project=project, text=job.get("cmd"), after=(lambda: finish_ref(h)) if held else None,
                  caller=h._CALLER_IDENTITY, record=not nested)
