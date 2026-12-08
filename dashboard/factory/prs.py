"""The PR view: one row per PR at the furthest stage it has reached, read from the API object that server.build() makes.

A row's `state` is one of STATES; `stage` is the station the page draws it at. Each project is read by its landing
adapter from the project options ("ledger", "jobs", "pulls"), so the code names no project. A "direct" project has no
merge batch: its PR goes from Merge straight to Release, and never waits for a batch or a verdict. `rows(api, now)` also
reads an older moment of the same object: a fact counts only once its time is at or before `now`. The landing queues,
the queue jobs and the running batches have no history, so they count only near the moment the object was built.
"""
import re

RECENT_S = 3600      # landed, fixed forward or reverted in the last hour
LIVE_S = 120         # snapshot-only facts count this close to built_at
AT_MERGE_S = 300     # a direct project's PR shows at Merge this long, then at Release (no live release to wait for)
TITLE_MAX = 60

STATES = {           # state -> (stage, words)
    "in_gate": ("landing", "in gate"),
    "waiting_gate": ("landing", "waiting for a gate"),
    "landed": ("merge", "landed"),
    "in_batch": ("batch", "in batch"),
    "waiting_batch": ("batch", "waiting for a batch"),
    "red_batch": ("verdict", "red batch"),
    "culprit": ("verdict", "culprit"),
    "reverted": ("revert", "reverted"),
    "fixed_later": ("revert", "fixed by a later landing"),
    "released": ("release", "released"),
    "direct": ("release", "straight from Merge, no merge batch"),
    "verified": ("release", "verified green"),
    "no_verdict": ("batch", "no verdict after an hour"),
    "no_release": ("merge", "no release after an hour"),
}
GREEN = {"green", "passed"}
RED = {"red", "inherited"}
PR_LABEL = re.compile(r"\bPR #(\d+)\b")
TASK = re.compile(r"(\d+)$")


def short(title):
    title = " ".join(str(title or "").split())
    return title if len(title) <= TITLE_MAX else title[:TITLE_MAX - 1].rstrip() + "…"


def task_id(value):
    m = TASK.search(str(value or ""))
    return m.group(1) if m else None


def at_or_before(t, now):
    return t is not None and t <= now


class Rows:
    """PR facts by (line, id); id is the PR number, or the landed commit for a project that lands jobs, or the queued
    job. A commit seen with its PR is that PR's row from then on, so a PR named only by its commit is never a second row."""

    def __init__(self):
        self.by, self.pr_of = {}, {}

    def get(self, line, pr=None, sha=None, ident=None):
        short = (sha or "")[:8]
        if pr is None and not ident:
            pr = self.pr_of.get((line, short))
        elif pr is not None and short:
            self.pr_of[line, short] = pr
            if (line, short) in self.by and (line, pr) not in self.by:
                self.by[line, pr] = dict(self.by.pop((line, short)), pr=pr, key=pr)
        key = (line, pr if pr is not None else ident or short)
        if key not in self.by:
            self.by[key] = {"line": line, "pr": pr, "sha": short or None, "title": None, "task": None,
                            "ready": None, "gate_start": None, "landed": None, "batch": None, "batch_start": None,
                            "verdict_at": None, "verdict": None, "running": False, "gate": None, "jobs": [],
                            "gates": [], "red": None, "culprit": None, "revert": None, "back": False, "key": key[1]}
        r = self.by[key]
        if sha and not r["sha"]:
            r["sha"] = sha[:8]
        return r


def red_rows(api, line):
    return (((api.get("reds") or {}).get("lines") or {}).get(line) or {}).get("last") or []


def red_open(red, now):
    return at_or_before(red.get("red_at"), now) and (red.get("closed_at") is None or red["closed_at"] > now)


def read_reds(rows, line, reds, now, members):
    """Culprits, reverts and the PRs inside a red batch that is still open at `now`."""
    for red in reds:
        if not at_or_before(red.get("red_at"), now):
            continue
        open_now = red_open(red, now)
        if open_now:
            for r in members(red):
                r["red"] = r["red"] or red.get("run") or red.get("batch")
        c = red.get("culprit") or {}
        named = (red.get("bisect") or {}).get("finished_at")
        if not (c.get("pr") or c.get("sha")) or not at_or_before(named or red["red_at"], now):
            continue
        r = rows.get(line, c.get("pr"), c.get("sha"))
        r["task"] = r["task"] or task_id(c.get("job"))
        rv = red.get("revert") or {}
        if rv.get("state") == "landed" and at_or_before(rv.get("landed_at"), now):
            r["revert"] = {"state": "reverted", "ref": rv.get("ref"), "at": rv["landed_at"]}
        elif not open_now and red.get("closed_at"):
            if not r["revert"]:
                r["revert"] = {"state": "fixed_later", "ref": None, "at": red["closed_at"]}
        elif open_now:
            r["culprit"] = red.get("run") or red.get("batch")


def read_ledger(rows, line, api, now, live):
    flow = api.get("flow") or {}
    land = (api.get("landing") or {}).get(line) or {}
    if live:
        for x in land.get("active") or []:
            r = rows.get(line, x["pr"])
            r["gate"] = "in_gate"
            r["ready"] = now - x.get("asked_s", 0)
            r["gate_start"] = now - x.get("ran_s", 0)
        for x in (land.get("queued") or []) + (land.get("held") or []):
            r = rows.get(line, x["pr"])
            r["gate"] = r["gate"] or "waiting_gate"
            r["ready"] = now - x.get("waited_s", 0)
    L = (api.get("landings") or {}).get(line) or {}
    for x in L.get("last") or []:
        if not at_or_before(x.get("at"), now):
            continue
        r = rows.get(line, x["pr"], x.get("sha"))
        r.update(title=r["title"] or x.get("title"), landed=x["at"], batch=x.get("batch") or x.get("tested_by"))
        if at_or_before(x.get("tested_at"), now):
            r.update(verdict=x.get("tested_state") or x.get("verdict"), verdict_at=x["tested_at"])
    for x in flow.get("batch_history") or []:
        if x.get("line") != line or not at_or_before(x.get("at"), now):
            continue
        r = rows.get(line, x["pr"])
        r.update(title=r["title"] or x.get("title"), landed=r["landed"] or x["at"])
        if at_or_before(x.get("started_at"), now):
            r["batch_start"] = r["batch_start"] or x["started_at"]
        if at_or_before(x.get("finished_at"), now):   # its own first batch, not a later one that covers it
            r.update(verdict={"reverted": "red", "culprit": "red"}.get(x["outcome"], x["outcome"]), verdict_at=x["finished_at"])
    for b in flow.get("batches") or []:
        if b.get("line") != line:
            continue
        for p in b.get("prs") or []:
            r = rows.get(line, p["pr"])
            r["title"] = r["title"] or p.get("title")
            if r["batch"] in (None, b["run"]):
                r.update(batch=b["run"], batch_start=b.get("start") or r["batch_start"])
                r["running"] = live and b.get("state") == "running"
                if b.get("end") and at_or_before(b["end"], now) and b.get("state") not in ("running", None):
                    r.update(verdict=r["verdict"] or b["state"], verdict_at=r["verdict_at"] or b["end"])
    for a in (flow.get("calls") or {}).get("answers") or []:
        if at_or_before(a.get("at"), now) and (line, a.get("pr")) in rows.by:
            rows.by[(line, a["pr"])]["gates"].append({"at": a["at"], "ran_s": a.get("ran_s"), "word": a.get("word"),
                                                      "gates": a.get("gates")})
    for x in flow.get("back") or []:
        if (line, x.get("pr")) in rows.by or x.get("back"):
            r = rows.get(line, x["pr"], x.get("sha"))
            r["task"] = r["task"] or task_id(x.get("lane"))
            r["title"] = r["title"] or x.get("title")
            r["back"] = bool(x.get("back")) and at_or_before(x.get("at"), now)

    def members(red):
        run = red.get("run")
        return [r for r in rows.by.values() if r["line"] == line and r["batch"] == run
                or r["line"] == line and r["verdict"] in RED and r["verdict_at"] == red.get("red_at")]
    read_reds(rows, line, red_rows(api, line), now, members)


def read_jobs(rows, line, api, now, live):
    L = (api.get("landings") or {}).get(line) or {}
    reds = red_rows(api, line)
    for x in L.get("last") or []:
        if not at_or_before(x.get("time"), now):
            continue
        r = rows.get(line, None, x.get("sha"))
        r.update(task=r["task"] or task_id(x.get("job")), landed=x["time"], batch=x.get("batch"))
        r["title"] = r["title"] or (f"job {x['job']}" if x.get("job") else None)
        if at_or_before(x.get("batch_at"), now):
            r.update(verdict=x.get("batch_verdict"), verdict_at=x["batch_at"])
    if live:
        for b in L.get("running") or []:
            for m in b.get("rows") or []:
                r = rows.get(line, None, m.get("sha"))
                r.update(batch=b.get("name"), batch_start=b.get("time"), running=True)
                r["task"] = r["task"] or task_id(m.get("job"))
        for i, q in enumerate(L.get("queue") or []):
            r = rows.get(line, ident=f"job {q['job']}")
            r.update(gate="waiting_gate", ready=q.get("time"), task=task_id(q["job"]), title=f"job {q['job']}")

    def members(red):
        name = red.get("batch")
        out = []
        for r in rows.by.values():
            if r["line"] != line or r["verdict"] not in RED:
                continue
            if r["batch"] == name or r["verdict"] == "inherited" and red["red_at"] <= (r["verdict_at"] or 0):
                out.append(r)
        return out
    read_reds(rows, line, reds, now, members)


def read_pulls(rows, line, api, now, live):
    """Merged pull requests. A project with a merge batch (Heavy) also has each PR's first batch in the flow's
    batch_history and the running batches in its verdicts: a batch tests main at its tip, so it covers every
    landing after the newest green tip, up to and including its own."""
    landed = []
    for x in ((api.get("landings") or {}).get(line) or {}).get("last") or []:
        if at_or_before(x.get("at"), now):
            r = rows.get(line, x["pr"], x.get("sha"))
            r.update(title=x.get("title"), landed=x["at"], ready=x.get("requested_at"))
            landed.append(r)
    for x in (api.get("flow") or {}).get("batch_history") or []:
        r = rows.by.get((line, x.get("pr")))
        if x.get("line") == line and r and r["landed"] and at_or_before(x.get("finished_at"), now):
            r.update(batch=x.get("run"), batch_start=x.get("started_at"), verdict_at=x["finished_at"],
                     verdict={"reverted": "red", "culprit": "red"}.get(x["outcome"], x["outcome"]))
    green = max((r["landed"] for r in landed if r["verdict"] in GREEN), default=0)
    after = sorted((r for r in landed if r["landed"] > green), key=lambda r: r["landed"])
    for r in after:
        if r["verdict"] in RED:
            r["red"] = r["batch"] or "after the last green"
    running = ((api.get("verdicts") or {}).get(line) or {}).get("running") or []
    for b in running if live else []:
        head = (b.get("head") or b.get("sha") or "")[:8]
        tip = next((i for i, r in enumerate(after) if head and r["sha"] and r["sha"].startswith(head)), None)
        for r in after[:tip + 1] if tip is not None else []:
            if r["verdict"] is None:
                r.update(batch=b.get("run"), batch_start=api["built_at"] - (b.get("ran_s") or 0), running=True)


ADAPTERS = {"ledger": read_ledger, "jobs": read_jobs, "pulls": read_pulls}


def read_queue_jobs(rows, lines, api, now):
    """Gate jobs in the queue that name their PR ("PR #N ...")."""
    for j in api.get("jobs") or []:
        m = PR_LABEL.search(j.get("label") or "")
        if not m or j.get("station") != "landing" or j.get("line") not in lines:
            continue
        r = rows.get(j["line"], int(m.group(1)))
        r["jobs"].append(j["k"])
        if j.get("state") == "running":
            r["gate"] = "in_gate"
            start = now - (j.get("ran_s") or 0)
            r["gate_start"] = min(r["gate_start"] or start, start)
        else:
            r["gate"] = r["gate"] or "waiting_gate"
            ready = now - (j.get("waited_s") or 0)
            r["ready"] = min(r["ready"] or ready, ready)


def state_of(r, option, release, green_to, now):
    """The furthest stage the PR has reached at `now`, or None when it left the view.

    green_to: the newest landing time a green batch covers on this line; main is linear, so that batch verified
    every landing before it too."""
    rv = r["revert"]
    reverted = rv and rv["state"] == "reverted"
    if reverted and (r["back"] or now - rv["at"] < RECENT_S):
        return "reverted"
    if r["culprit"]:
        return "culprit"
    if rv and now - rv["at"] < RECENT_S:
        return rv["state"]
    if r["red"]:
        return "red_batch"
    if r["landed"] is None or reverted:
        return r["gate"]
    recent = now - r["landed"] < RECENT_S
    released = release and at_or_before(release.get("at"), now) and r["landed"] <= release["at"]
    if released and (recent or option["batch"] and r["verdict"] not in GREEN):
        return "released"
    if option.get("type") == "direct":
        if release and release.get("at"):
            return None if released else "landed" if recent else "no_release"
        return None if not recent else "landed" if now - r["landed"] < AT_MERGE_S else "direct"
    if option["batch"]:
        if r["verdict"] in GREEN or r["verdict"] not in RED and r["landed"] <= green_to and not r["running"]:
            return "verified" if recent else None
        if r["running"]:
            return "in_batch"
        if r["verdict"] not in RED:
            return "waiting_batch" if recent else "no_verdict"
    return "landed" if recent else None


def rows(api, now=None):
    """API object -> the `prs` list: one row per PR in view, newest landing or request first."""
    now = api["built_at"] if now is None else now
    live = abs(now - api["built_at"]) <= LIVE_S
    options = {o["id"]: o for o in api.get("projects") or []}
    facts = Rows()
    if live:
        read_queue_jobs(facts, set(options), api, now)
    for line, option in options.items():
        read = ADAPTERS.get(option.get("landing"))
        if read:
            read(facts, line, api, now, live)
    green_to = {}
    for r in facts.by.values():
        if r["verdict"] in GREEN and r["landed"]:
            green_to[r["line"]] = max(green_to.get(r["line"], 0), r["landed"])
    out = []
    for r in facts.by.values():
        option = options[r["line"]]
        state = state_of(r, option, (api.get("release") or {}).get(r["line"]), green_to.get(r["line"], 0), now)
        if not state:
            continue
        stage, words = STATES[state]
        if state in ("in_batch", "red_batch") and (r["batch"] or r["red"]):
            words += f" {r['red'] or r['batch']}" if state == "red_batch" else f" {r['batch']}"
        out.append({
            "key": f"{r['line']}:{r['key']}",
            "line": r["line"], "pr": r["pr"], "sha": r["sha"], "title": short(r["title"]),
            "stage": stage, "state": state, "sub": words, "batch": r["batch"], "back": r["back"] and state == "reverted",
            "times": {"ready": r["ready"], "gate_start": r["gate_start"], "landed": r["landed"],
                      "batch_start": r["batch_start"], "verdict": r["verdict_at"]},
            "verdict": r["verdict"], "revert": r["revert"], "task": r["task"], "jobs": r["jobs"],
            "gates": sorted(r["gates"], key=lambda g: g["at"]),
        })
    out.sort(key=lambda x: -(x["times"]["landed"] or x["times"]["ready"] or x["times"]["gate_start"] or now))
    return out
