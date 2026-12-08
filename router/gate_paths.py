"""Gate storage paths and caller-side reservation failures."""
import fcntl
import hashlib
import json
import math
import os
import time


RESERVATION_FAILED = "storage_reservation_failed"
RESERVE_HOST_REASON = "storage reservation: this job exhausted its attempts"


class ReserveError(RuntimeError):
    """A failed storage request and its stable retry fingerprint."""
    def __init__(self, message, fingerprint):
        super().__init__(message)
        self.fingerprint = fingerprint


def rule(machine, lane):
    value = machine.get('gate_storage')
    if lane != 'gate' or not isinstance(value, dict):
        return None
    base = value.get('base_dir')
    floor = value.get('min_free_gb')
    if (not isinstance(base, str) or not os.path.isabs(base)
            or os.path.normpath(base) != base or not base.endswith('/compute-router.noindex')
            or isinstance(floor, bool) or not isinstance(floor, (float, int))
            or not math.isfinite(floor) or floor < 30):
        raise ValueError('invalid gate storage path or floor')
    return value


def allowed(machine, base):
    setting = rule(machine, 'gate')
    return isinstance(base, str) and base in (machine.get('base_dir', 'compute-router.noindex'),
                    setting['base_dir'] if setting else None)


def reserve_diagnostic(output, wt_name, redact):
    """Return a safe log line and stable fingerprint for a runner refusal."""
    busy = "HEAVY_COPY_BUSY: %s: " % wt_name
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        message = line.removeprefix("RuntimeError: ")
        if message in ("HEAVY_GATE_STORAGE_FLOOR",
                        "fresh caller copy reservation protocol required; no copy input was written",
                        "the same job already has a remote runner; refusing another sync",
                        "copy process guard unavailable; no copy input was written"):
            return message, message
        if message.startswith(busy):
            reason = message[len(busy):]
            if reason in ("another reserved/running/uncollected job", "unknown or linked copy metadata",
                          "unknown source commit needs a fresh copy without old Git state",
                          "copy lock held", "live process still uses copy"):
                return message, reason
            if reason.startswith("a process still uses the copy: "):
                return busy + "a process still uses the copy", "a process still uses the copy"
    last_line = lines[-1] if lines else ""
    return redact(output), hashlib.sha256(last_line.encode("utf-8", "replace")).hexdigest()


def reserve_fingerprint(error):
    if isinstance(error, ReserveError):
        return error.fingerprint
    if isinstance(error, RuntimeError):
        return "%s: %s" % (type(error).__name__, error)
    return "%s: %s %s" % (type(error).__name__, getattr(error, "errno", None), getattr(error, "returncode", None))


def reserve_failure_reason(eligible, excluded, attempts):
    failed = sorted(name for name in eligible if excluded.get(name) == RESERVE_HOST_REASON)
    if failed:
        return "%s: %d attempts on %s" % (RESERVATION_FAILED, attempts, ", ".join(failed))


def finish_failed_reservation(why, rec, registration):
    if not why.startswith(RESERVATION_FAILED + ":"):
        return False
    try:
        os.unlink(registration)
    except OSError:
        pass
    rec.update(host=None, exit=98, attempt_class="infra", attempt_reason=RESERVATION_FAILED,
               proof_reason=RESERVATION_FAILED, command_ended=False, warning=why)
    return True


def claim_wt(base, registry, host, lr, info, write_json_atomic, avoid=(), fixed=None):
    """Copy name for this job on host. A copy that another live job on the same host is using gets a sibling copy
    (<name>-s2, -s3 ...) so a second sync never rewrites files under a running job (e.g. two e2e shards)."""
    os.makedirs(registry, exist_ok=True)
    with open(os.path.join(registry, ".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        busy = set(avoid)
        for f in os.listdir(registry):
            if not f.endswith(".json") or os.path.join(registry, f) == lr:
                continue
            try:
                j = json.load(open(os.path.join(registry, f)))
                os.kill(j["pid"], 0)
                if j.get("host") == host and j["pid"] != os.getpid():
                    busy.add(j.get("wt_name"))
            except (ProcessLookupError, ValueError, KeyError, OSError):
                pass
        name, n = base, 1
        while name in busy:
            n += 1
            name = "%s-s%d" % (base, n)
        if fixed:
            name = fixed                    # a per-job overlay copy is this job's alone
        info = dict(info, host=host, wt_name=name)
        try:
            with open(lr) as stream:
                previous = json.load(stream)
            if previous.get("host") == host and previous.get("placed_at"):
                # Copy claims must keep the admitted job's memory facts until execution starts.
                for key in ("placed_at", "mem_peak_s", "mem_fp_gb", "mem_ask_gb"):
                    if key in previous:
                        info[key] = previous[key]
        except (OSError, ValueError):
            pass
        info.setdefault("placed_at", info.get("start", time.time()))
        write_json_atomic(lr, info)
    return name
