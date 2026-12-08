"""Heavy's side of one job on an outside runner plug (router/outside.py): pure functions that heavy.py calls.

Heavy asks a plug only on a queue go. Standard library only."""
import re

import outside

REMOVED_FLAG = re.compile(r"--(?:provider|provider-size|[a-z0-9]+-only|[a-z0-9]+-size)")
REMOVED_VALUED = re.compile(r"--(?:provider|provider-size|[a-z0-9]+-size)")
REMOVED_ENV = re.compile(r"COMPUTE_(?:PROVIDER|[A-Z0-9]+_ONLY)")
REMOVED_NOTICE = ("heavy: ignored removed option(s) %s: outside runners start only on a queue go; "
                  "this job runs as a normal job")


def removed_options(argv, environ, valued):
    """The options and variables of the removed provider-only path, taken out of one call.

    argv: heavy's words after the program name. Only heavy's own option position is read: the words before the
    command (after `where`), up to `--` or the first word that is no option. valued: heavy's options that take a
    value, so a value is never read as an option. -> (argv without them, the environment names to drop, their
    names for the notice)."""
    head = argv[:1] if argv[:1] == ["where"] else []
    words, kept, names = list(argv[len(head):]), [], []
    while words and words[0].startswith("-") and words[0] != "--":
        word = words.pop(0)
        if REMOVED_FLAG.fullmatch(word):
            names.append(word)
            if REMOVED_VALUED.fullmatch(word) and words:
                words.pop(0)
            continue
        kept.append(word)
        if word in valued and words:
            kept.append(words.pop(0))
    drop = sorted(name for name, value in environ.items() if REMOVED_ENV.fullmatch(name) and value not in (None, ""))
    return head + kept + words, drop, names + drop


# ---- the queue go -------------------------------------------------------------------------------------------
NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,40}")
OUTSIDE_DEADLINE_S = 21600       # deadline_s of a start that no guard and no execution rule bounds
OUT_CAP_BYTES = 64 << 20         # held or streamed output of one run
WHY_MAX = 160                    # a plug's why in a refusal reason
ENV_PREFIX = "HEAVY_OUTSIDE_"    # marks that heavy sets and reads itself across a re-exec


def go(placement):
    """The queue's go for an outside start -> (plug, class), or None (fail closed). The old go names the plug as
    `provider` and the class as `source.id`; the new go has `plug` and `class`. Only in order mode with the queue
    owning the overflow rule."""
    if not isinstance(placement, dict) or placement.get("mode") != "order" or placement.get("overflow") != "queue":
        return None
    found = placement.get("overflow_go")
    if not isinstance(found, dict):
        return None
    source = found.get("source")
    plug = found.get("plug") or found.get("provider")
    cls = found.get("class") or (source.get("id") if isinstance(source, dict) else None)
    if all(isinstance(one, str) and NAME.fullmatch(one) for one in (plug, cls)):
        return plug, cls
    return None


def upper(plug):
    """A plug name in a variable name: upper-cased, other characters as _."""
    return re.sub(r"[^A-Z0-9]", "_", plug.upper())


def switch(plug, suffix):
    """A caller switch named after a plug: COMPUTE_<PLUG>_<SUFFIX>."""
    return "COMPUTE_%s_%s" % (upper(plug), suffix)


def plug_env_prefix(plug):
    """HEAVY_<PLUG>_: the variables of a plug's own service. They never reach a job."""
    return "HEAVY_%s_" % upper(plug)


def needs(os_filter, cpus, mem_gib, capabilities, browser, docker, services, timing_sensitive, whole_host, git,
          commit, repo, node, gate):
    """The job's declared needs: one canonical object for `offer` and `start` (the plug binds its ticket to it)."""
    return {"os": os_filter or None, "arch": None, "cpus": max(1, int(cpus)), "mem_gib": mem_gib or None,
            "disk_gib": None, "capabilities": sorted(capabilities or ()), "browser": bool(browser),
            "docker": bool(docker), "services": bool(services), "secret_env": False,
            "timing_sensitive": bool(timing_sensitive), "whole_host": bool(whole_host), "git": git,
            "commit": commit or None, "repo": repo or None, "node": node or None, "gate": bool(gate)}


SECRET_NAME = ("SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE_KEY", "API_KEY", "ACCESS_KEY",
               "AUTHORIZATION")


def secret_environment(environment):
    """True when an environment name looks like a secret: an outside runner gets no credential."""
    return any(word in str(key).upper() for key in environment for word in SECRET_NAME)


# ---- the refusal bound --------------------------------------------------------------------------------------
REFUSAL_LIMIT = 3                # after this many refusals a job asks no plug again
REFUSAL_BACKOFF_S = 60.0         # after refusal n, no ask for REFUSAL_BACKOFF_S * 2^(n-1) seconds
COMMAND_REFUSALS = ("not eligible", "start refused:", "argv")
REFUSALS_ENV = ENV_PREFIX + "REFUSALS"
NOT_BEFORE_ENV = ENV_PREFIX + "RETRY_NOT_BEFORE"


def refusals(environ):
    """(count, not_before) of this job's refusals, carried in the environment across a re-exec. A value that is
    not a number reads as the limit: the job asks no plug."""
    try:
        count = int(environ.get(REFUSALS_ENV) or 0)
        not_before = float(environ.get(NOT_BEFORE_ENV) or 0)
    except ValueError:
        return REFUSAL_LIMIT, float("inf")
    return (count, not_before) if count >= 0 and not_before == not_before else (REFUSAL_LIMIT, float("inf"))


def may_ask(environ, now):
    """None when the job may ask a plug now, else the reason."""
    count, not_before = refusals(environ)
    if count >= REFUSAL_LIMIT:
        return "refused_%d_times" % REFUSAL_LIMIT
    return "retry_backoff" if now < not_before else None


def command_refusal(why):
    """True when a plug refused the command itself at start: another ask gets the same answer."""
    text = str(why or "")
    text = text[len("claim refused: "):] if text.startswith("claim refused: ") else text
    return text.startswith(COMMAND_REFUSALS)


def count_refusal(environ, now, why=None, at_start=False):
    """Count one refusal (an offer with take false, or a start that ended at prepare before `accepted`) in environ.
    A start refused for the command itself counts as the last one at once. -> the new count."""
    count = refusals(environ)[0] + 1
    if at_start and command_refusal(why):
        count = max(count, REFUSAL_LIMIT)
    count = min(count, REFUSAL_LIMIT)
    environ[REFUSALS_ENV] = str(count)
    environ[NOT_BEFORE_ENV] = repr(now + REFUSAL_BACKOFF_S * 2 ** (count - 1))
    return count


# ---- the requeue bound --------------------------------------------------------------------------------------
REQUEUE_LIMIT = 3                # after this many requeues from an outside start a job asks no plug again
REQUEUES_ENV = ENV_PREFIX + "REQUEUES"


def count_requeue(environ):
    """Count in environ one outside start that sent the job back to the queue and was no refusal (left at
    `accepted`, ended before execution, ended by the guest as infrastructure). -> True when it was the last one:
    the job then waits for the local hosts only. A value that is not a number reads as the limit."""
    try:
        count = int(environ.get(REQUEUES_ENV) or 0) + 1
    except ValueError:
        count = REQUEUE_LIMIT
    count = min(count, REQUEUE_LIMIT) if count > 0 else REQUEUE_LIMIT
    environ[REQUEUES_ENV] = str(count)
    return count >= REQUEUE_LIMIT


# ---- the run ------------------------------------------------------------------------------------------------
def start_request(job, job_id, offer, job_needs, root, files, never_sync_globs, rel_cwd, argv, env, env_paths, pulls,
                  pull_changed, default_node, remote_ref, git_commit, git_refs, node_heap_gib, deadline_s, queued_at):
    """The start fields of the contract (section 3). `require` is set by outside.start. The class is the offer's:
    the ticket binds it. Results come back into root. git_index is the plug's choice."""
    return {"job": job, "job_id": job_id, "ticket": offer.ticket, "class": offer.cls, "needs": job_needs,
            "root": root, "files": list(files), "never_sync_globs": list(never_sync_globs or ()), "rel_cwd": rel_cwd,
            "argv": list(argv), "env": dict(env), "env_paths": env_paths, "pulls": list(pulls),
            "pull_changed": bool(pull_changed), "default_node": default_node, "output_root": root,
            "output_env_paths": env_paths, "remote_ref": remote_ref, "git_commit": git_commit or None,
            "git_refs": list(git_refs or ()) or None, "git_index": None, "node_heap_gib": node_heap_gib,
            "deadline_s": deadline_s, "out_cap_bytes": OUT_CAP_BYTES, "queued_at": queued_at}


class Abort(Exception):
    """Raised from the event callback to leave a run before execution: the plug cancels when the connection closes."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Output:
    """The command's output of one run. Live: each `out` event goes to its stream at once. Held: the events go to
    one file (up to cap bytes) and reach the streams only with emit(), when the run is final."""

    def __init__(self, hold_path=None, cap=None):
        self.hold_path, self.size, self.overflow, self.emitted = hold_path, 0, False, False
        self.cap = OUT_CAP_BYTES if cap is None else cap
        self.file = open(hold_path, "wb") if hold_path else None

    def write(self, fd, data, streams):
        if self.file is None:
            self._send(fd, data, streams)
            return
        if self.overflow or self.size + len(data) > self.cap:
            self.overflow = True
            return
        self.size += len(data)
        self.file.write(bytes([fd]) + len(data).to_bytes(4, "big") + data)

    @staticmethod
    def _send(fd, data, streams):
        stream = streams[fd]
        target = getattr(stream, "buffer", None)
        if target is not None:
            stream.flush()
            target.write(data)
            target.flush()
        else:
            stream.write(data.decode("utf-8", "replace"))
            stream.flush()

    def emit(self, streams):
        """Print the held output, in the order it arrived. One time only."""
        if self.file is None or self.emitted:
            return
        self.emitted = True
        self.file.close()
        with open(self.hold_path, "rb") as held:
            while True:
                head = held.read(5)
                if len(head) < 5:
                    break
                self._send(head[0], held.read(int.from_bytes(head[1:], "big")), streams)

    def close(self):
        if self.file is not None and not self.file.closed:
            self.file.close()


# What heavy does with the end of a run (the stage rule).
REFUSED = "refused"              # ended at prepare before `accepted`: an answer; counts against the refusal bound
REQUEUE = "requeue"              # ended before execution: the job goes back to the queue with its original queue time
REMOTE_REF = "remote_ref"        # the runner refused a --remote-ref input, at any stage: final, exit 75
COPY_BACK = "copy_back"          # the command ended and its files did not come back: final
GUEST = "guest"                  # the runner itself ended the command as infrastructure
RETRY = "retry"                  # infra in or after execution with a confirmed cancel: heavy's infra retry budget
INFRA = "infra"                  # infra in or after execution, cancel not confirmed: final, exit 98
OVERFLOW = "overflow"            # the output did not fit the plug's cap or heavy's own: not a complete result
FINAL = "final"                  # the command's own result


def outcome(end, accepted, held_overflow=False):
    """What the end of a run means, before the caller's own rules (single attempt, held output, the gate guard).
    held_overflow: heavy's own hold of the output is not complete (Output.overflow)."""
    facts = end.facts or {}
    if end.refused == "remote_ref":
        return REMOTE_REF
    if not accepted:
        return REFUSED
    if outside.PHASES.index(end.stage) < outside.PHASES.index("execution"):
        return REQUEUE
    if end.stage == "copy_back" and str(end.why or "").startswith("copy-back failed"):
        return COPY_BACK
    if end.infra:
        if facts.get("cancel") == "confirmed":
            return RETRY
        if "cancel" not in facts and (facts.get("guest_infra") or end.why == "guest infrastructure"):
            return GUEST
        return INFRA
    if end.out_overflow or held_overflow:
        return OVERFLOW
    return FINAL


def timed_out(end):
    """True when the run was stopped at its deadline (by heavy's client or by the plug)."""
    return not end.infra and end.exit == outside.TIMEOUT_EXIT and bool(
        (end.facts or {}).get("timeout") or str(end.why or "").startswith("deadline_s"))


def cancel_unconfirmed(end):
    """True when the plug did not confirm that the run is stopped: another plug start could be a second run."""
    return (end.facts or {}).get("cancel") == "unconfirmed"


def guest_reason(end):
    """The runner's own text for a guest infrastructure end."""
    return str((end.facts or {}).get("guest_infra") or end.why or "guest infrastructure")
