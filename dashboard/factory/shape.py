"""Pure data shaping for the CI factory page: queue jobs -> product line, station, label, late mark.

Shaping uses the startup project rows (factory_config.PROJECTS).
Tests can feed recorded queue answers.
"""
import json
import math
import re
import shlex
import statistics as st

import factory_config as config
from job_identity import gate_task, queue_row_ok
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

# lane -> station; the queue's own start target per lane is "due" (= waited - late in its answer)
LATE_MIN_S = 300          # a wait under 5 min of open time is never late
LATE_FACTOR = 4           # late = open wait over 4x the lane's start target (rule R145)

# the light gate is part of Landing. bisect and revert (revert-only, rule R080/R099: no fix on top)
# are the return loop under the main line (red verdict -> ... -> back to Agent work).
STATIONS = [
    {"id": "work", "name": "Agent work", "lanes": "work"},
    {"id": "landing", "name": "Landing", "lanes": "gate, hotfix"},
    {"id": "merge", "name": "Merge"},
    {"id": "batch", "name": "Merge batch", "lanes": "batch"},
    {"id": "verdict", "name": "Verdict"},
    {"id": "release", "name": "Release", "lanes": "release"},
    {"id": "bisect", "name": "Bisect", "loop": True},
    {"id": "revert", "name": "Revert", "loop": True},
]

def line_of(project, projects=None):
    """The enrolled project of a task name (`<project>-...`, the merge-batch task forms included), of a path in its
    controller checkout, or of a path holding its name, repository name or `owner__repo` mirror folder."""
    project = (project or "").rstrip("/")
    projects = config.PROJECTS if projects is None else projects
    for name in sorted(projects, key=len, reverse=True):
        if project.startswith(name + "-"):
            return name
    for name, rules in projects.items():
        if rules.get("checkout") and (project + "/").startswith(rules["checkout"].rstrip("/") + "/"):
            return name
    for part in reversed([part for part in project.split("/") if part]):
        for name, rules in projects.items():
            repo = rules["github"]
            if part == name or part.lower() in (repo.rsplit("/", 1)[-1].lower(), repo.replace("/", "__").lower()):
                return name
    return "other"



def topic_line(name, cwd, repo=None, projects=None):
    """The enrolled project of a task store topic: its folder is in the project's checkout, the folder's origin is the
    project's repository (repo: owner__repo), or its name holds the project's id or display name as whole words."""
    projects = config.PROJECTS if projects is None else projects
    folder = (cwd or "").rstrip("/") + "/"
    for line, rules in projects.items():
        checkout = (rules.get("checkout") or "").rstrip("/")
        if (checkout and cwd and folder.startswith(checkout + "/")) or (repo and repo == rules["github"].replace("/", "__")):
            return line
    words = lambda text: " %s " % " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))
    said = words(name)
    for line, rules in projects.items():
        if any(words(label).strip() and words(label) in said for label in (line, config.project_name(line, rules))):
            return line
    return "other"

def other_name(job, gate_label=None):
    """The name of a job that lands in line "other": its gate's display name, else its repository or checkout
    folder."""
    if gate_label:
        return clean(gate_label)
    for value in (job[k] for k in ("repo", "project") if isinstance(job.get(k), str) and job[k]):
        base = re.split(r"[/\\]", value.rstrip("/\\"))[-1]
        if base and not re.fullmatch(r"task-\d+|tip-checkout.*", base):
            return clean(base)
    return None


def gate_pr(job):
    """The PR a Landing job tests: the PR its caller published (None: a branch-head run), else its pull ref, else the
    PR its task name carries, read by the one gate task parser (job_identity.gate_task)."""
    if "pr" in job:
        return int(job["pr"]) if re.fullmatch(r"[1-9][0-9]{0,9}", str(job["pr"] or "")) else None
    ref = re.fullmatch(r"(?:refs/)?pull/([1-9][0-9]{0,9})/(?:head|merge)", str(job.get("ref") or ""))
    if ref:
        return int(ref[1])
    for task in (job.get("task"), str(job.get("shape") or "").split("|")[-1]):
        if parsed := gate_task(task):
            return parsed[2]
    return None


def station_of(lane, batch, task="", line="other"):
    if lane == "batch" and batch:
        return "batch"
    if lane in ("gate", "hotfix"):
        return "landing"            # a gate's test jobs are crates on Landing
    if lane == "release" or (line != "other" and task.startswith(line + "-lifecycle-")):
        return "release"
    return "work"


LABELS = [
    (r"verify-local\.py --shard (\d+/\d+)", lambda m: f"verify shard {m.group(1)}"),
    (r"runner\.sh browser", lambda m: "browser gate"),
    (r"\.kitland-\w+/runner\.py", lambda m: "land gate"),
    (r"merge-history", lambda m: "structure proof"),
    (r"regenjob", lambda m: "regen job"),
    (r"spawnSync", lambda m: "spec group"),
    (r"--shard=(\d+/\d+)", lambda m: f"shard {m.group(1)}"),
    (r"tests/([\w-]+?)(?:-e2e)?(?:\.test)?\.mjs", lambda m: m.group(1).replace("lobby-", "") + (" e2e" if "e2e" in m.group(0) else "")),
    (r"E2E_PROOF_DIR", lambda m: "browser e2e run"),
    (r"vitest run[^\n]*?(test/[\w/.-]+)", lambda m: "vitest " + m.group(1).rstrip("/").split("/")[-1].replace(".test.ts", "")),
    (r"npm run typecheck;? (?:&& )?npm run lint", lambda m: "typecheck + lint + tests"),
    (r"npm run typecheck", lambda m: "typecheck"),
    (r"scripts/check-([\w-]+)\.mjs", lambda m: m.group(1).replace("-", " ") + " check"),
    (r"scripts/(?:[\w.-]+/)*([\w-]+)\.mjs", lambda m: m.group(1).replace("-", " ")),
    (r"unittest (\w+)", lambda m: "unit tests " + m.group(1)),
    (r"python3 \.([\w-]+)\.py", lambda m: m.group(1).replace("-", " ")),
    (r"python3 ([\w-]+)\.py", lambda m: m.group(1).replace("-", " ")),
    (r"node \.?([\w-]+)\.mjs", lambda m: m.group(1).replace("-", " ")),
    (r"bash \.([\w-]+)\.sh", lambda m: m.group(1).replace("-", " ")),
    (r"control\.sh (\w+)", lambda m: (config.RENTED_HOST or "outside runner") + " " + m.group(1)),
    (r"(?:^|/|\s)([\w-]+)\.sh\b", lambda m: m.group(1).replace("-", " ") + " script"),
    (r"git init", lambda m: "git fixture job"),
]


def label_of(cmd, project="", klass=""):
    cmd = cmd or ""
    project = project or ""
    if "tip-checkout" in project:
        return "release tip smoke" if "smoke" in project else "release tip check"
    for pat, f in LABELS:
        m = re.search(pat, cmd)
        if m:
            return clean(f(m))[:28]
    if "TMPDIR/proof" in cmd:
        return "browser e2e run"
    return {"generic": "agent job", "compute": "compute job", "browser": "browser job"}.get(klass, "job")


def command_caller(cmd):
    """Name only the executable or script; never expose inline code or command arguments."""
    try:
        words = shlex.split(cmd or "")
    except ValueError:  # queue commands can end part way through a quoted inline wrapper
        words = (cmd or "").split()
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", words[0]):
        words.pop(0)
    if not words:
        return "caller not recorded"
    program = words[0].rsplit("/", 1)[-1]
    if re.fullmatch(r"python[\d.]*|node|bash|sh|zsh", program):
        for word in words[1:]:
            if word in ("-c", "-e", "--eval", "-m", "--"):
                break
            if not word.startswith("-") and re.search(r"\.(?:py|mjs|cjs|js|sh|zsh)$", word):
                return clean(word.rsplit("/", 1)[-1])[:48]
    return clean(program)[:48]


def caller_label(job):
    task = str(job.get("task") or "")
    part = re.fullmatch(r"author-preflight-(.+)-\d+", task)
    caller = (part.group(1).replace("-", " ") if part else
              "land dry" if "land-dry" in task else
              "host probe" if re.search(r"(?:host-match|probe)", task) else
              "tip check" if "tip" in task else
              "land gate" if re.search(r"(?:quick|gate)", task) else "")
    owner = job.get("caller_job")
    if owner and str(owner).isdigit() and not part:
        caller += (" · " if caller else "") + "job " + str(owner)
    if not caller:
        caller = command_caller(job.get("cmd"))
    return clean(caller)[:120]


def job_label(job):
    task = str(job.get("task") or "")
    owner = str(job.get("caller_job") or "")
    if task.startswith("author-preflight-"):
        return T("{Web} author preflight") + (" (job " + owner + ")" if owner.isdigit() else "")
    if task.startswith("land-dry-"):
        return T("{App} land dry ") + clean(task[len("land-dry-"):]).replace("-", " ")[:28]
    label = label_of(job.get("cmd"), job.get("project"), job.get("class"))
    if label in ("compute job", "agent job", "browser job", "job") and task and not re.search(r"[/\\]", task):
        return clean(task).replace("-", " ")[:48]
    if label in ("compute job", "agent job", "browser job", "job"):
        caller = command_caller(job.get("cmd"))
        runtime = "Python" if re.fullmatch(r"python[\d.]*", caller) else "JavaScript" if caller == "node" else caller
        line = line_of(job.get("repo") or job.get("project"))
        brand = {T("{web}"): T("{Web} "), T("{app}"): T("{App} "), T("{agent}"): T("{Agent} ")}.get(line, "")
        return brand + runtime + " " + str(job.get("lane") or "work") + " check"
    return label


_PATH = re.compile(r"(?:/[\w.@+-]+){2,}/?")
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def clean(text):
    """Remove paths and IP addresses from any text that reaches the page."""
    return _IP.sub("host", _PATH.sub("…", str(text)))


# Why a job waits: the queue gives one refusal per host ("host: text; host: text"). Each text maps to one
# kind. Hosts that only say "overflow host: linux1 can take the job" are a lane rule that sends the job to linux1:
# they are not the reason, the linux1 refusal is. Order = which kind names the wait when hosts differ.
WHY_KINDS = (  # (kind, words shown, test on the refusal text)
    # rule R135: heavy's home check on linuxbox decides first: the tool pins the job to macOS, or the
    # start memory line refuses it (home.jsonl "not_home"). The queue's own reasons of the Macs come after it.
    ("os", "needs macOS (set by the tool)", lambda t: "wants --os darwin" in t),
    # rule R130: linuxbox lacks what the job needs (a tool, a requirement, a denied command path)
    ("mac", "needs a Mac", lambda t: t.startswith("tool missing") or "command matches deny" in t or " not offered" in t),
    ("homemem", "start memory line", lambda t: t.startswith("home start memory")),
    ("closed", "closed", lambda t: "closed for new starts" in t or " is closed" in t
                                   or t.startswith("home work: waiting for the")),
    ("mem", "memory guard", lambda t: "memory guard" in t or "mem free" in t or "swap" in t or "memory pressure" in t
                                      or "MemAvailable" in t),
    # a disk check that could not run is not a full disk
    ("diskcheck", "disk check failed", lambda t: "disk" in t and ("probe failed" in t or "marker" in t or "unknown" in t)),
    ("diskslow", "disk slow", lambda t: t.startswith("disk slow")),
    ("disk", "disk floor", lambda t: t.startswith("disk ") or "disk free" in t),
    ("whole", "whole-host slot", lambda t: "whole-host" in t),
    ("quiet", "needs a quiet host", lambda t: "quiet host" in t),
    ("slot", "slot limit", lambda t: "slots full" in t or "gate slot" in t),
    ("hold", "held for an older job", lambda t: t.startswith("held for") or t.startswith("kept for") or "goes first" in t),
    ("cpu", "CPU full", lambda t: "CPU" in t or "idle" in t or "peak model" in t or "load1" in t),
    ("turn", "starting", lambda t: t.startswith("turn on")),
)
WHY_ORDER = [k for k, _, _ in WHY_KINDS]
HOME_HOST = config.HOME_HOST
BUSY_KINDS = {"mem", "cpu", "slot", "hold", "turn", "whole", "quiet", "diskslow"}   # a host busy now, not broken


def why_parts(why):
    """'host: text; host: text' -> [(host, kind, text)]; kind None when no rule matches."""
    out = []
    for p in (why or "").split("; "):
        host, _, text = p.partition(": ")
        if not text:
            continue
        # the memory guard's text names its biggest holders after "; biggest: " (ciq status); that is part of
        # the host's reason, not a host
        if host.strip() == "biggest" and out:
            h0, k0, t0 = out[-1]
            out[-1] = (h0, k0, t0 + "; " + p)
            continue
        kind = next((k for k, _, test in WHY_KINDS if test(text)), None)
        if "overflow host" in text:
            kind = "overflow"
        out.append((host.strip(), kind, text))
    return out


def routed_hosts(routing):
    out = {}
    for host, row in ((routing or {}).get("machines") or {}).items():
        if not isinstance(row, dict) or row.get("enabled") is False:
            continue
        lane_off = ((row.get("jobs") or {}).get("lane_off") or {}).get("*") or []
        out[host] = {"roles": list(row.get("roles") or []), "lane_off": list(lane_off)}
    return out


DEFAULT_RULES = routed_hosts(config.SHIPPED_ROUTING)


def host_rules(routing):
    """Use the shipped host rules when the live routing file cannot be read."""
    return routed_hosts(routing) or dict(DEFAULT_RULES)


def order_display_hosts(hosts, rules, home, stats_ids=None, host_order=None):
    """Configured hosts, agent home, routing order, then other hosts. Overflow stays last."""
    stats_ids = stats_ids or {}
    order = {host: i for i, host in enumerate(dict.fromkeys((*(host_order or ()), home, *rules)))}

    def host_id(row):
        return stats_ids.get(row["id"], row["id"])

    def rank(row):
        hid = host_id(row)
        return hid == config.RENTED_HOST, order.get(hid, len(order))

    return [dict(row, agent_home=host_id(row) == home) for row in sorted(hosts, key=rank)]

def add_home_refusals(status, refusals, now, max_age=120):
    """heavy's home check refuses a work job on the home host before the queue sees it (home.jsonl, "not_home"). The
    queue then names only the other hosts. refusals: {job: (ts, host, why)}. A waiting job whose newest home refusal
    is a home check (start memory, disk floor, macOS or a tool it lacks) of the last max_age s gets "<host>: <why>" in its queue why. -> new status."""
    if not refusals or not status:
        return status
    out = dict(status)
    rows = []
    for j in status.get("waiting") or []:
        r = refusals.get(str(j.get("job")))
        if r and not str(j.get("why") or "").startswith("turn on") and now - r[0] <= max_age and (str(r[2] or "").startswith(("home start memory", "disk ", "tool missing")) or "wants --os" in str(r[2] or "")
                                                     or "command matches deny" in str(r[2] or "") or " not offered" in str(r[2] or "")) \
                and not str(j.get("why") or "").startswith(r[1] + ": ") and ("; " + r[1] + ": ") not in str(j.get("why") or ""):
            why = str(r[2])
            if why.startswith(r[1] + ": "):
                why = why[len(r[1]) + 2:]
            j = dict(j, why=(r[1] + ": " + why) + ("; " + j["why"] if j.get("why") else ""))
        rows.append(j)
    out["waiting"] = rows
    return out


def home_refusals(lines):
    """home.jsonl lines -> {job: (ts, host, why)} of the newest "not_home" row per job."""
    import datetime as _dt
    out = {}
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("ev") != "not_home" or not r.get("job") or r.get("dry"):
            continue
        try:
            t = _dt.datetime.fromisoformat(str(r.get("ts"))).timestamp()
        except (TypeError, ValueError):
            continue
        out[str(r["job"])] = (t, str(r.get("host") or ""), r.get("why"))
    return out


def allowed_hosts(rules, lane, klass):
    """The hosts a job of this lane and class may use (None = no rules known)."""
    if not rules:
        return None
    out = set()
    for h, r in rules.items():
        if lane and lane in r["lane_off"]:
            continue
        if klass and r["roles"] and klass not in r["roles"]:
            continue
        out.add(h)
    return out


def _usable(host, allowed, rules):
    return allowed is None or host not in (rules or {}) or host in allowed


def why_detail(why, allowed=None, rules=None):
    """The queue's why -> {k: kind, h: [hosts], t: short words}. The kind is the one of the hosts that could take the
    job (not the overflow ones, and not hosts its lane and class may never use: `allowed`, from allowed_hosts);
    several kinds: the first in WHY_ORDER, the others listed in `also`."""
    if not why:
        return None
    if why.startswith("turn on"):
        hs = [h.strip() for h in why[8:].split(",")]
        return {"k": "turn", "h": [h for h in hs if _usable(h, allowed, rules)] or hs, "t": "starting"}
    if "no mini can run" in why:
        return {"k": "nofit", "h": [], "t": "no host fits"}
    parts0 = [p for p in why_parts(why) if p[1] != "overflow"]
    parts = [p for p in parts0 if _usable(p[0], allowed, rules)]
    if parts0 and not parts:   # every refusal came from hosts it may not use: it waits for one it may use
        return {"k": "other", "h": [], "t": "waits for a host it may use"}
    if not parts:
        return {"k": "other", "h": [], "t": clean(why)[:40]}
    by = {}
    for host, kind, text in parts:
        by.setdefault(kind or "other", []).append((host, text))
    kinds = sorted(by, key=lambda k: WHY_ORDER.index(k) if k in WHY_ORDER else 99)
    k = kinds[0]
    if k == "turn" and len(kinds) > 1:      # a turn on one host is a start, not a wait reason; name the others
        k = kinds[1]
    words = dict((kk, w) for kk, w, _ in WHY_KINDS)
    out = {"k": k, "h": [h for h, _ in by[k]], "t": words.get(k) or clean(by[k][0][1])[:40]}
    if k == "hold":   # "held for <job> (gate)": say for which lane's job the host is held
        lanes = sorted({m.group(1) for _, t in by[k] for m in [re.search(r"(?:held|kept) for \S+ \((\w+)", t)] if m})
        if len(lanes) == 1:
            out["t"] = "held for a %s job" % lanes[0]
    if k == "closed":
        txt = " ".join(t for _, t in by[k]).lower()
        out["t"] = f"closed by the {config.CLOSURE_SOURCE}" if config.CLOSURE_SOURCE in txt else "closed"
    # rule R135/R127: the deciding limit in plain words (wait_limit), and every host's reason (tooltip)
    if any(p[1] == "os" for p in parts):
        out = {"k": "os", "h": [], "t": words["os"]}
    elif any(p[1] == "mac" for p in parts):
        out = {"k": "mac", "h": [], "t": words["mac"]}
    if len(kinds) > 1:
        out["also"] = [kk for kk in kinds if kk != out["k"]]
    lim = wait_limit(parts, allowed, rules)
    if lim:
        out["lim"] = lim
    out["r"] = [[h, words.get(kk) or clean(t)[:40]] for h, kk, t in parts]
    return out


def closed_words(host, text):
    """'mini2 closed for new starts: restart for macOS 27.2.1 update (...)' -> 'mini2 closed for restart'."""
    if config.CLOSURE_SOURCE in text.lower():
        return f"{host} closed by the {config.CLOSURE_SOURCE}"
    m = re.search(r"closed for new starts:\s*([^:(;]+)", text)
    why = (m.group(1).strip() if m else "").split(" for ")[0].strip()
    return "%s closed for %s" % (host, why) if why else "%s closed" % host


def wait_limit(parts, allowed=None, rules=None):
    """Return the main limit for a job in the shared queue, or None.

    Name a host only for the home host's own start check or a closed Mac when only Macs can run the job.
    """
    if not parts:
        return None
    macs = [p for p in parts if p[0] != HOME_HOST]
    closed = [p for p in macs if p[1] == "closed"]
    home = [p for p in parts if p[0] == HOME_HOST and p[1] not in ("turn", "os", "mac", None)]
    words = dict((kk, w) for kk, w, _ in WHY_KINDS)
    if any(p[1] == "os" for p in parts):
        return "needs macOS (set by the tool)" + (" · " + closed_words(closed[0][0], closed[0][2]) if closed else "")
    if any(p[1] == "mac" for p in parts):
        return "needs a Mac" + (" · " + closed_words(closed[0][0], closed[0][2]) if closed else "")
    if home:
        return config.HOST_NAMES.get(HOME_HOST, HOME_HOST) + ": " + (words.get(home[0][1]) or clean(home[0][2])[:40])
    if closed and allowed is not None and HOME_HOST not in allowed:
        return "Macs only: " + closed_words(closed[0][0], closed[0][2])
    if all(p[1] in BUSY_KINDS or p[1] == "closed" for p in parts):
        return "all hosts busy"
    # rule R130: busy hosts plus a host under its disk floor (mini3: "disk internal ... < N GB")
    if all(p[1] in BUSY_KINDS or p[1] in ("closed", "disk") for p in parts) and any(p[1] in BUSY_KINDS for p in parts):
        return "all hosts busy or low on disk"
    return None


def why_short(why, allowed=None, rules=None):
    d = why_detail(why, allowed, rules)
    if not d:
        return None
    if d["k"] == "turn":
        return "next in line"
    if d["k"] == "closed":
        return ", ".join(d["h"]) + " " + d["t"]
    return d["t"] + (" on " + ", ".join(d["h"]) if d["h"] else "")


OUTSIDE_PCT = 90   # a host at or over this CPU with 0 queue jobs is busy outside the queue


def cpu_pct(cpu_busy, cores):
    """Convert measured busy cores to a percentage."""
    if not all(type(value) in (int, float) and math.isfinite(value) for value in (cpu_busy, cores)) or cores <= 0:
        return None
    return round(100 * min(1.0, max(0.0, cpu_busy / cores)))


# rule R125/R126: the Machines view and the Factory view read one host state. The Machines view used
# only its own stats agent (a push within 6 s), so mini1 showed "offline" while the queue ran jobs on it.
STATE_FRESH_S = 120


def measured_cpu(sample, queue_age):
    """Use the queue's CPU sample rather than its admission reservation."""
    if sample.get("fresh") and sample.get("age") is not None and queue_age is not None:
        if queue_age <= 30 and queue_age + sample["age"] <= STATE_FRESH_S:
            row = sample.get("sample") or {}
            return cpu_pct(row.get("cpu_now"), row.get("cores"))
    return None


def host_state(hid, q, push, job_seen_at, now):
    """One host state for both views.
    q: the ciq status answer (or None); push: {"online": bool, "t": last report} from the host's stats agent (the
    Machines page), or None; job_seen_at: the last time a job ran on the host.
    Online: the queue's sample of the host is fresh (<= 2 min) and a job ran or a probe passed in the last 2 min;
    or the stats agent reports now. A failing probe is a warning on an online host, not "offline"."""
    q = q or {}
    q_age = max(0.0, now - float(q.get("at") or now)) if q else None
    row = (q.get("hosts") or {}).get(hid) or {}
    smp = (q.get("samples") or {}).get(hid) or {}
    ages = []                                  # each probe that answered: heavy's host report, the mini sampler
    if row.get("age") is not None and q_age is not None:
        ages.append(float(row["age"]) + q_age)
    if smp.get("fresh") and smp.get("age") is not None and q_age is not None:
        ages.append(float(smp["age"]) + q_age)
    probe_age = min(ages) if ages else None
    ciq_fresh = probe_age is not None and probe_age <= STATE_FRESH_S
    running = sum(1 for r in (q.get("running") or []) if r.get("host") == hid) or int(row.get("running") or 0)
    job_recent = running > 0 or (job_seen_at is not None and now - job_seen_at <= STATE_FRESH_S)
    probe_ok = ciq_fresh            # a probe answer with CPU and memory numbers came in the last 2 min
    push = push or {}
    agent_on = bool(push.get("online"))
    warn = []
    lost = [c for c in ((q.get("capability_loss") or {}).get(hid) or []) if isinstance(c, dict) and c.get("state") == "failing"]
    if lost:
        warn.append("probe regressed: " + ", ".join(str(c.get("cap")) for c in lost[:4]) + (" +%d" % (len(lost) - 4) if len(lost) > 4 else ""))
    elif smp and not smp.get("fresh") and (ciq_fresh or agent_on):
        warn.append("probe failing: no queue sample for %s" % (dur_s(smp["age"] + (q_age or 0)) if smp.get("age") is not None else "a while"))
    online = (ciq_fresh and (job_recent or probe_ok)) or agent_on
    if online and not agent_on and push:
        t = push.get("t")
        warn.append("stats agent silent" + (" for " + dur_s(now - t) if t else "") + "; CPU and memory from the queue")
    if online:
        why = ("jobs run on it" if running else "the queue's probe answered %s ago" % dur_s(probe_age)) if ciq_fresh else "its stats agent reports"
    else:
        why = "no queue probe or job in the last 2 min"
        if push:
            why += "; stats agent silent" + (" for " + dur_s(now - push["t"]) if push.get("t") else "")
    out = {"online": bool(online), "warn": warn, "why": why, "probe_age_s": None if probe_age is None else round(probe_age),
           "agent": agent_on, "push_t": push.get("t"), "cpu_pct": measured_cpu(smp, q_age)}
    if row.get("cores"):
        out["mem_pct"] = (100 - row["mem_free_pct"]) if row.get("mem_free_pct") is not None else None
    return out


def dur_s(s):
    s = max(0, int(s or 0))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d m" % (s // 60)
    return "%d h %d m" % (s // 3600, s % 3600 // 60)


def machine_state(host, hid, q, rules, caps, seen, now):
    routed = hid in rules
    state = host_state(hid, q if routed else None, push_of(host), seen.get(hid), now)
    rows = caps.get(hid) if routed and isinstance(caps, dict) else None
    state["unavailable"] = sorted(name for name, row in rows.items() if isinstance(row, dict)
                                  and row.get("ok") is False and not row.get("last_ok")) if isinstance(rows, dict) else []
    if not routed:
        state["cpu_pct"] = (host.get("now") or {}).get("cpu")
    return state


def machines_merge(api, states, ids):
    """Apply Factory's measured CPU and use queue memory when the stats agent is silent."""
    out = dict(api or {})
    hosts = []
    for h in out.get("hosts") or []:
        hid = ids.get(h.get("id"))
        st = states.get(hid)
        if st is None:
            hosts.append(h)
            continue
        h = dict(h, factory_host=hid, online=st["online"],
                 cif={"warn": st["warn"], "why": st["why"], "agent": st["agent"], "unavailable": st.get("unavailable", [])})
        n = h.get("now") or {}
        if n.get("host"):
            h["now"] = n = dict(n, cpu=st["cpu_pct"])
            if st["online"] and not st["agent"] and n.get("ram_total") and st.get("mem_pct") is not None:
                n.update(ram_used=n["ram_total"] * st["mem_pct"] / 100, cif_numbers="queue")
        hosts.append(h)
    out["hosts"] = hosts
    return out


OVERFLOW_SLOTS, OVERFLOW_SLOT_S = 24, 300


def overflow_row(obj, slots, now):
    """The Machines page's outside runner row from a Factory snapshot: the configured rented host's name, state
    (paused while closed, active while it runs jobs, else standby), running jobs and their labels, and the most jobs it
    ran in each of the last OVERFLOW_SLOTS slots of OVERFLOW_SLOT_S seconds, oldest first. slots ({slot number: most
    jobs}) carries the history between snapshots and keeps only those slots. Without a connected outside runner (no
    such host in the snapshot) the row is "Cloud overflow" in state unconfigured, with no jobs and no slots."""
    row = next((h for h in obj.get("hosts") or [] if config.RENTED_HOST and h.get("id") == config.RENTED_HOST), None)
    if row is None:
        return {"name": "Cloud overflow", "state": "unconfigured", "jobs": 0, "labels": [], "why": None,
                "slot_s": OVERFLOW_SLOT_S, "slots": []}
    running = sorted(j.get("label") or j.get("k") or "" for j in obj.get("jobs") or []
                     if j.get("state") == "running" and j.get("host") == row["id"])
    here = int(now // OVERFLOW_SLOT_S)
    slots[here] = max(slots.get(here, 0), len(running))
    for old in [k for k in slots if k <= here - OVERFLOW_SLOTS]:
        del slots[old]
    closed = row.get("closed")
    return {"name": row.get("name") or row["id"], "state": "paused" if closed else "active" if running else "standby",
            "jobs": len(running), "labels": running[:4], "why": (closed or {}).get("why") or None,
            "slot_s": OVERFLOW_SLOT_S, "slots": [slots.get(k, 0) for k in range(here - OVERFLOW_SLOTS + 1, here + 1)]}


def push_of(machines_host):
    """A Machines page /api host -> {"online", "t"}: t is its newest connectivity sample (sent every 5 s)."""
    n = (machines_host or {}).get("now") or {}
    c = n.get("conn") or []
    return {"online": bool((machines_host or {}).get("online")), "t": c[-1][0] if c else None}


def closed_rows(queue_closed, ciq_closed):
    """The queue's closed rows, with CIQ's closed.json filling a missing host or a missing reason (rule R124)."""
    out = {k: dict(v) for k, v in (queue_closed or {}).items() if isinstance(v, dict)}
    for k, v in (ciq_closed or {}).items():
        if not isinstance(v, dict):
            continue
        row = out.setdefault(k, dict(v))
        if not str(row.get("reason") or "").strip() and v.get("reason"):
            row["reason"] = v["reason"]
    return out


def host_flags(hid, jobs, pct, closed, now):
    """Tile flags: closed (ciq close; reason, until) and busy outside the queue."""
    out = {"outside": bool(pct is not None and pct >= OUTSIDE_PCT and jobs == 0), "closed": None}
    row = (closed or {}).get(hid)
    if isinstance(row, dict) and float(row.get("until") or 0) > now:
        why = str(row.get("reason") or "")
        out["closed"] = {"by": config.CLOSURE_SOURCE if config.CLOSURE_SOURCE in why.lower() else "close", "why": clean(why)[:200], "until": row.get("until")}
    return out


CMD_PATH_PART = r"""[^\s/'\";&|<>()]+"""
CMD_PATH_START = r"(?<![\w./:$])/"
CMD_ABS_EXE = re.compile(rf"""^((?:env\s+)?(?:[a-zA-Z_]\w*=\S+\s+)*)(['\"]?)/(?:{CMD_PATH_PART}/)*({CMD_PATH_PART})\2(?=\s|$)""")
CMD_WORKTREE = re.compile(rf"{CMD_PATH_START}(?:{CMD_PATH_PART}/)*(?:cow-)?worktrees/task-\d+(/|(?![\w.-]))")
CMD_TEMP_PATH = re.compile(
    rf"(?:\$\{{TMPDIR\}}|\$TMPDIR|{CMD_PATH_START}(?:private/)?(?:var/folders/[^/\s]+/[^/\s]+/T|var/tmp|tmp|dev/shm))"
    rf"/({CMD_PATH_PART})(/?)"
)
CMD_TEMP_NAME = re.compile(r"(?<![\w.-])(?:tmp\.[a-zA-Z0-9]{6,}|tmp[a-z0-9_]{8})(?![\w.-])")
CMD_SHARD = re.compile(r"""(?<![^\s'\"])(['\"]?)--shard(?:\s+|=)\d+/\d+\1(?=$|[\s'\";&|])""")
CMD_HASH = re.compile(r"(?<![\w])(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}(?![\w])", re.I)
CIQ_CMD_LIMIT = 120  # CIQ status clips the command at this length.


def cmd_key(cmd):
    """Match a command across checkout paths, temporary names, shards and revisions."""
    text = (cmd or "").strip()
    text = CMD_ABS_EXE.sub(r"\1\3", text)
    text = CMD_WORKTREE.sub(lambda m: "" if m[1] else "<worktree>", text)
    text = CMD_TEMP_PATH.sub(lambda m: "" if m[2] else m[1] if "." in m[1] else "<tmp>", text)
    text = re.sub(r"(?<![\w./])\./(?=\w)", "", text)
    text = CMD_TEMP_NAME.sub("<tmp>", text)
    text = CMD_SHARD.sub("--shard=<shard>", text)
    text = CMD_HASH.sub("<hash>", text)
    return re.sub(r"\s+", " ", text)


def usual_from_log(records):
    """Index passing Heavy runs by full command and by the prefix reported by CIQ."""
    runs, prefixes = {}, {}
    for r in records:
        cmd = r.get("cmd")
        if r.get("duration_s") and r.get("exit") == 0 and cmd:
            key = cmd_key(cmd)
            runs.setdefault(key, []).append(float(r["duration_s"]))
            if len(cmd) >= CIQ_CMD_LIMIT:
                prefixes.setdefault(cmd_key(cmd[:CIQ_CMD_LIMIT]), set()).add(key)
    usual = {k: (st.median(v), len(v)) for k, v in runs.items() if len(v) >= 2}
    for prefix, keys in prefixes.items():
        usual[(prefix,)] = usual.get(next(iter(keys))) if len(keys) == 1 else None
    return usual


# rule R094: "copying" is the real copy-in of a running job: from its placement (the caller's running record,
# placed_at) to the start of its command on the host (the host report, heavy's probe-<host>-*.json, phase "run", start).
# Copy-in can finish within one page refresh (5 s), so the icon stays at least COPY_MIN_S after placement.
# When a report after placement omits the command, hold the icon for COPY_HOLD_S from the report time.
# started_at keeps the start time from an earlier report if a later report misses the running job.
COPY_MIN_S = 6
COPY_HOLD_S = 8


def copy_until(placed_at, row, probe_t, now, started_at=None):
    """Epoch until which a running job shows "copying", or None. row: its line in the host report (None: not in it);
    probe_t: the time of that host report; started_at: its command start seen before."""
    if not isinstance(placed_at, (int, float)) or placed_at <= 0:
        return None
    if row and (row.get("phase") or "run") == "run" and isinstance(row.get("start"), (int, float)):
        end = float(row["start"])          # the command started: the copy-in ended then
    elif isinstance(started_at, (int, float)):
        end = float(started_at)
    elif isinstance(probe_t, (int, float)) and probe_t >= placed_at:
        end = probe_t + COPY_HOLD_S        # at the report the command had not started
    else:
        end = placed_at                    # no host report since the placement: the minimum only
    end = max(end, placed_at + COPY_MIN_S)
    return round(end, 1) if end > now else None


def is_late(job):
    """Open wait (owner-closed time excluded) over LATE_FACTOR x the start target and at least LATE_MIN_S."""
    due = job.get("due_s")
    if job["state"] != "waiting" or job.get("wait_paused") or due is None:
        return False
    wait = job.get("active_wait_s", job["waited_s"])
    return wait > LATE_FACTOR * due and wait >= LATE_MIN_S


def host_id(h):
    if not h:
        return None
    rented = config.RENTED_HOST
    return rented if rented and (str(h) == rented or str(h).startswith(rented + "-")) else str(h)


def queue_rows(status, state):
    return [j for j in status.get(state) or [] if queue_row_ok(j)]


def jobs_from_status(status, cmd_usual=None, step_usual=None, rules=None, projects=None, task_line=None):
    """ciq status answer -> list of page jobs. cmd_usual: usual_from_log(); step_usual: {(line, station): (s, src)};
    rules: host_rules() (wait reasons name only hosts the job may use); task_line(caller job) -> the line of a job that
    names no project but has a caller job."""
    cmd_usual = cmd_usual or {}
    step_usual = step_usual or {}
    project_rules = config.PROJECTS if projects is None else projects
    out = []
    # rule R127: the place of a waiting job in the one shared queue, per lane, in the queue's order
    lane_n, lane_i = {}, {}
    for j in queue_rows(status, "waiting"):
        lane_n[j.get("lane")] = lane_n.get(j.get("lane"), 0) + 1
    for state, arr in (("running", queue_rows(status, "running")), ("waiting", queue_rows(status, "waiting"))):
        for j in arr:
            project, cmd = j.get("project") or "", j.get("cmd") or ""
            # The App land-dry contract names its non-Git checkout children.
            tagged = T("{app}") if str(j.get("task") or "").startswith("land-dry-") else j.get("repo") or project
            line = line_of(tagged, project_rules)
            for value in (project, j.get("task"), str(j.get("shape") or "").split("|")[0]):
                if line == "other":
                    line = line_of(value, project_rules)
            lane = j.get("lane")
            batch = j.get("merge_batch") if lane == "batch" else None
            if not isinstance(batch, dict) or not all(isinstance(batch.get(k), str) and batch[k] for k in ("project", "id")):
                batch = None
            if batch and batch["project"] in project_rules:
                line = batch["project"]
            if line == "other" and task_line and j.get("caller_job"):
                line = task_line(j["caller_job"])
            gate_label = config.GATE_JOB_LABELS.get(j.get("project")) if str(j.get("task") or "").startswith("cr-pr-gate-") else None
            gate_suite = j.get("factory_gate")
            station = "landing" if gate_label or gate_suite else station_of(lane, batch, str(j.get("task") or ""), line)
            # rule R129/R106: a Agent job in the gate lane is a PR landing only when it is Agent's own
            # verify-local check; other gate-lane jobs of Agent's line (the CI admin's kit test harness) are agent checks
            if station == "landing" and line == T("{agent}") and not gate_suite and not re.search(r"verify-local\.py", cmd):
                station = "work"
            job = {"id": str(j.get("job", ""))[-4:], "k": str(j.get("job", "")), "line": line, "station": station, "lane": lane,
                   "class": j.get("class"), "state": state, "label": gate_label or job_label(j), "caller": caller_label(j),
                   "cpu": round(j.get("cpu") or 0, 1), "waited_s": int(j.get("waited") or 0)}
            if batch:
                job["merge_batch"] = {k: batch[k] for k in ("project", "id")}
            if gate_suite:
                project_name = clean(config.project_name(line, project_rules[line]) if line in project_rules else line)
                job["caller"] = f"{project_name} · {gate_suite} gate"
                job["gate_suite"] = gate_suite
            if line == "other" and (name := other_name(j, gate_label)):
                job["other_name"] = name
            if station == "landing" and (line != "other" or gate_suite) and (pr := gate_pr(j)):
                job["pr"] = pr
                job["label"] = f"PR #{pr} · {job['label']}"
            elif gate_suite and j.get("gate_head"):
                job["gate_head"] = j["gate_head"]
                job["label"] = f"{j['gate_head']} head · {job['label']}"
            if state == "running":
                job["host"] = host_id(j.get("host"))
                job["ran_s"] = int(j.get("ran") or 0)
                if j.get("paused") or j.get("paused_s"):
                    job.update(paused=j["paused"], paused_s=j["paused_s"])
                key = cmd_key(cmd)
                u = cmd_usual.get((key,), cmd_usual.get(key)) if len(cmd) == CIQ_CMD_LIMIT else cmd_usual.get(key)
                if u:
                    job["usual_s"], job["usual_src"] = int(u[0]), f"same command: median of {u[1]} passing runs (heavy log)"
                else:
                    s = step_usual.get((line, station))
                    job["usual_s"], job["usual_src"] = (int(s[0]), s[1]) if s and s[0] else (None, None)
            else:
                late = j.get("late")
                lane_i[j.get("lane")] = lane_i.get(j.get("lane"), 0) + 1
                job["qpos"], job["qn"] = lane_i[j.get("lane")], lane_n[j.get("lane")]
                job["due_s"] = int(j["waited"] - late) if late is not None and j.get("waited") is not None else None
                why = j.get("why")
                if batch and (why or "").startswith(("waits for the merge batch turn:", "merge batch rotation:")):
                    job.update(why="waiting for turn", why_k="batch_rotation")
                else:
                    ok = allowed_hosts(rules, lane, j.get("class"))
                    job["why"] = why_short(why, ok, rules)
                    d = why_detail(why, ok, rules)
                    if d:
                        job["why_k"], job["why_h"] = d["k"], d["h"]
                        if d.get("lim"):
                            job["why_lim"] = d["lim"]
                        if d.get("r"):
                            job["why_r"] = d["r"]
                if j.get("active_wait_s") is not None:
                    job.update(active_wait_s=int(j["active_wait_s"]), wait_paused=bool(j.get("wait_paused")))
                job["late"] = is_late(job)
            out.append(job)
    return out


def bottleneck(jobs):
    """Station with the most late waiting jobs (tie: more late seconds); None when nothing is late."""
    n, secs = {}, {}
    for j in jobs:
        if j["state"] == "waiting" and j.get("late"):
            n[j["station"]] = n.get(j["station"], 0) + 1
            secs[j["station"]] = secs.get(j["station"], 0) + j["waited_s"]
    if not n:
        return None, {}
    best = max(n, key=lambda s: (n[s], secs[s]))
    return best, n


def land_split(active, queued, now, run_start=None, first_req=None, gate_pr=None):
    """App land requests -> rows and counts, with the land tool's own words (`land status`).

    active: requests in active/ (the run that gates now) -> "in gate", never waiting and never late.
    queued: requests in queue/ -> waiting, except those with held=true -> "held" (also in active/, as land status does).
    Each request: {"pr", "asked" (ts), "group", "held", "behind"}. first_req: {pr: first requested ts} from the ledger.
    """
    first_req = first_req or {}
    out = {"active": [], "queued": [], "held": []}
    for r in active:
        if r.get("held"):
            continue
        out["active"].append({"pr": r["pr"], "ran_s": int(now - (run_start or r.get("asked") or now)),
                              "asked_s": int(now - first_req.get(r["pr"], r.get("asked") or now)),
                              "gate": r["pr"] == gate_pr, "group": r.get("group")})
    for r in list(queued) + [r for r in active if r.get("held")]:
        row = {"pr": r["pr"], "waited_s": int(now - (r.get("asked") or now)), "group": r.get("group")}
        if r.get("held"):
            out["held"].append(dict(row, behind=r.get("behind")))
        else:
            out["queued"].append(row)
    out["queued"].sort(key=lambda x: -x["waited_s"])
    out["held"].sort(key=lambda x: -x["waited_s"])
    out["counts"] = {"in_gate": len(out["active"]), "waiting": len(out["queued"]), "held": len(out["held"])}
    return out


FLOW_WINDOW_S = 600      # belts move with the work that left a station in the last 10 min


class Flow:
    """Counts jobs that left or reached each station, from the difference of two queue answers.

    update(now, jobs, landing_prs) takes the page jobs (with "k") and the open App land PR numbers.
    A running job that is gone has left its station ("done"); a new waiting job has reached it ("arrived").
    A PR that left the landing queue has left "landing". The first answer only sets the baseline.
    """

    def __init__(self, window=FLOW_WINDOW_S):
        self.window, self.prev, self.prev_prs, self.events, self.since = window, None, None, [], None

    def update(self, now, jobs, landing_prs=None):
        cur = {j["k"]: (j["state"], j["station"]) for j in jobs if j.get("k")}
        prs = set(landing_prs) if landing_prs is not None else None
        if self.prev is None:
            self.since = now
        else:
            for k, (state, station) in self.prev.items():
                if state == "running" and k not in cur:
                    self.events.append((now, station, "done"))
                elif state == "waiting" and k in cur and cur[k][1] != station:
                    self.events.append((now, station, "done"))
            for k, (state, station) in cur.items():
                if k not in self.prev:
                    self.events.append((now, station, "arrived"))
            if self.prev_prs is not None and prs is not None:
                for _ in self.prev_prs - prs:
                    self.events.append((now, "landing", "done"))
                for _ in prs - self.prev_prs:
                    self.events.append((now, "landing", "arrived"))
        self.prev, self.prev_prs = cur, prs
        cut = now - self.window
        self.events = [e for e in self.events if e[0] > cut]

    def counts(self, now):
        out = {}
        for t, station, kind in self.events:
            if t > now - self.window:
                c = out.setdefault(station, {"done": 0, "arrived": 0})
                c[kind] += 1
        return out

    def window_s(self, now):
        return int(min(self.window, now - self.since)) if self.since else 0


def shift_times(o, d):
    if isinstance(o, dict):
        return {k: (v + d if k in ("red_at", "started_at", "finished_at", "merged_at", "at", "landed_at", "end", "since", "step_at", "t0", "last_red",
                                         "closed_at", "green_at")
                    and isinstance(v, (int, float))
                    else shift_times(v, d)) for k, v in o.items()}
    if isinstance(o, list):
        return [shift_times(v, d) for v in o]
    return o
