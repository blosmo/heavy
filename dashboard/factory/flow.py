"""The CI process, shaped for the Factory floor: pure functions, no I/O.

Main line:   Agents -> Agent work -> Landing (gates side by side) -> Merge -> Post-merge batch -> Verdict -> Release -> Users
Return loop: Verdict (red) -> Bisect -> Revert -> Agent work: the culprit PR (and up to 5 dependents) goes back to its
             author's agent until it lands again
             (a PR with Reland-Of: #N, or the same lane) or the case ages out (BACK_KEEP_S).
             The undo commit lands on the branch but is not a path on the floor (rule R103/R104): it is the step
             "undo landed" in the case. Only Landing points into Merge.
Landing return (rule R104): a PR whose landing check answers RED or CONFLICT goes straight back to Agent work (it never
             merged, so there is nothing to revert). REFUSED and HELD are ours, not an agent return.
             Revert-only on every project (rule R080/R099): there is no fix on top.

A PR token is one PR (Web: one landing job) on its station:
  landing  gate (a `land now` call or the queue's active run), queued, held (the land tool holds it; none since 14 Nov)
  returned CONFLICT / RED (on the Landing -> Agent work path) and REFUSED / HELD (our marker) for RETURN_KEEP_S
  merge    landed, not yet in a batch window
  batch    in the window of a running batch
  verdict  in a finished window whose verdict is red or flaky (a release takes only a green commit)
  release  in the newest green window (releasable)
An episode is one culprit: red -> bisect -> pre-revert checks -> revert PR -> taken by the lander -> revert gate ->
landed -> green batch; or a failed revert (the step that failed is marked).
"""
from datetime import timedelta
import re
import statistics as st

import factory_config as config
import reds
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

RETURN_KEEP_S = 3600          # a returned PR stays beside Landing for 1 h
LANDED_KEEP_S = 6 * 3600      # landed PRs older than this have left the floor (Users)
TOKENS_MAX = 60
BACK_KEEP_S = 24 * 3600       # a reverted PR rests at Agent work ("back with its author") until it lands again, max 24 h
REVERT_ONLY_AT = 1794647640   # A culprit returns to its author after the revert.
WORDS = {"landed": "LANDED", "conflict": "CONFLICT", "red": "RED", "refused": "REFUSED", "abandoned": "REFUSED",
         "recovered": "LANDED", "gate-test": "RED", "gate-host": "INFRA", "error": "INFRA"}
# the serial land queue's own outcome words (land2/done) -> one plain reason; a cancel or dry run is no answer
SKIP_OUTCOMES = {"cancelled", "dry-run-green", "stopped-by-operator"}
OUTCOME_WHY = {"gate-test": "a test failed in its gate", "gate-host": "a test machine problem in its gate",
               "refused-stack": "its stack is not ready", "refused-names": "a name check failed", "refused-base": "its base is not main",
               "refused-head": "its head changed", "feat-moved-3-times": "main moved 3 times during its gate", "error": "land tool error"}


def day_start(now):
    d = config.local_time(now)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


# ---------------- land now ----------------
def history_start(now):
    return (config.local_time(day_start(now)) - timedelta(days=1)).timestamp()


def now_calls(in_flight, done, now, parse):
    """`land now` calls. in_flight: [(request, alive)] from now/<call>/request.json; done: [request] from now/done/*.json.
    -> {"gating": [{pr, step, rounds, gates, since, step_at, ran_s, step_s, alive}], "answers": [{pr, word, detail, at, ran_s}]}"""
    gating = []
    for r, alive in in_flight:
        since = parse(r.get("requestedAt"))
        step_at = parse(r.get("stepAt")) or since
        gating.append({"pr": r.get("pr"), "step": r.get("step") or "start", "rounds": r.get("rounds") or r.get("merges") or 0,
                       "gates": r.get("gates") or 0, "since": since, "step_at": step_at, "alive": bool(alive),
                       "ran_s": int(now - since) if since else None, "step_s": int(now - step_at) if step_at else None,
                       "mode": "now"})
    answers = []
    for r in done:
        o = r.get("outcome") or {}
        at = parse(r.get("finishedAt"))
        if not at or now - at > LANDED_KEEP_S:
            continue
        oc = o.get("outcome") or "?"
        if oc in SKIP_OUTCOMES:
            continue
        word = WORDS.get(oc) or ("REFUSED" if oc.startswith("refused") or oc.startswith("feat-moved") else oc.upper())
        since = parse(r.get("requestedAt"))
        answers.append({"pr": r.get("pr"), "word": word, "detail": short(o.get("detail") or o.get("reason") or OUTCOME_WHY.get(oc, "")),
                        "reason": o.get("reason"), "at": at, "ran_s": int(at - since) if since else None,
                        "rounds": r.get("rounds"), "gates": r.get("gates"), **({"job": r["job"]} if r.get("job") else {})})
    answers.sort(key=lambda a: -a["at"])
    gating.sort(key=lambda g: g["since"] or 0)
    return {"gating": gating, "answers": answers}


_PATH = re.compile(r"(?:/[\w.@+-]+){2,}/?")


def short(text, n=120):
    return _PATH.sub("…", " ".join(str(text).split()))[:n]


# ---------------- PR tokens ----------------
def ledger_returns(rows, now, parse):
    """App landing-ledger rows that did not land and go back to the author (the queue's not-landed rows and land
    now rows): verdictClass test -> RED, conflict -> CONFLICT. Other classes (feat-moving, host, ...) are ours, not a
    return. -> [{pr, word, detail, at}] of the last RETURN_KEEP_S."""
    def at_of(v):
        try:
            return parse(v) if v and v != "None" else None
        except (TypeError, ValueError):
            return None
    out = []
    for r in rows or []:
        if r.get("kind") == "revert" or r.get("outcome") != "not-landed":
            continue
        cls = str(r.get("verdictClass") or "")
        word = "RED" if cls == "test" else "CONFLICT" if "conflict" in cls else None
        at = at_of(r.get("gateFinishedAt")) or at_of(r.get("requestedAt"))
        if word and at and now - at < RETURN_KEEP_S and r.get("pr") is not None:
            pr = r["pr"]
            out.append({"pr": int(pr) if str(pr).isdigit() else pr, "word": word, "detail": short(r.get("why") or cls), "at": at,
                        **({"job": r["job"]} if r.get("job") else {})})
    return out


def app_tokens(calls, land, landed, windows, runs, kits, titles, now, returns=None):
    """calls: now_calls(); land: queue split (active/queued/held); landed: [(merged ts, pr, sha)];
    windows: {run id: {head, base, prs}}; runs: GitHub batch runs; kits: {run id: kit}; titles: {pr: title}."""
    out, seen = [], set()

    def add(pr, station, state, note="", word=None, at=None, group=None, job=None):
        if pr is None or (pr, station) in seen:
            return
        seen.add((pr, station))
        out.append({"key": "k%s" % pr, "line": T("{app}"), "pr": pr, "label": "#%s" % pr, "title": titles.get(pr) or titles.get(str(pr)),
                    "station": station, "state": state, "note": note, "word": word, "at": at, "group": group,
                    **({"job": job} if job else {})})
    for g in calls.get("gating") or []:
        add(g["pr"], "landing", "gate", "in gate · %s" % g["step"], at=g["since"])
    for p in (land or {}).get("active") or []:
        add(p["pr"], "landing", "gate", "in gate", at=now - (p.get("ran_s") or 0), group=p.get("group"))
    for p in (land or {}).get("queued") or []:
        add(p["pr"], "landing", "queued", "waits in the land queue", at=now - (p.get("waited_s") or 0), group=p.get("group"))
    for p in (land or {}).get("held") or []:
        add(p["pr"], "returned", "held", "held" + (" behind #%s" % p["behind"] if p.get("behind") else ""), word="HELD",
            at=now - (p.get("waited_s") or 0), group=p.get("group"))
    in_landing = {t["pr"] for t in out}
    # one answer per PR, the newest: a PR that landed after a RED is not back with its author. The queue's not-landed
    # rows (ledger_returns) count too; a `land now` answer for the same PR at the same time wins (it has the detail).
    newest, in_land_s = {}, {str(x) for x in in_landing}
    for a in sorted(list(calls.get("answers") or []) + list(returns or []), key=lambda a: -(a.get("at") or 0)):
        newest.setdefault(str(a["pr"]), a)
    for a in sorted(newest.values(), key=lambda a: -(a.get("at") or 0)):
        if a["word"] in ("CONFLICT", "RED", "REFUSED") and now - a["at"] < RETURN_KEEP_S and str(a["pr"]) not in in_land_s:
            add(a["pr"], "returned", "returned", a["detail"], word=a["word"], at=a["at"], job=a.get("job"))
    # landed PRs: where their batch window is now. Windows do not overlap (a PR is in the first batch after it landed).
    # Merge = landed after the newest batch with a verdict and not in a running window; Verdict = in that newest window
    # when red or flaky; Release = in the newest green window. Older PRs have left the floor (users).
    status = {str(r["databaseId"]): r for r in runs}
    at_sha = {(sha or "")[:8]: t for t, pr, sha in landed}
    holder = {}
    for rid, w in (windows or {}).items():
        for p in (w or {}).get("prs") or []:
            holder[p] = rid
    fin = [r for r in sorted(runs, key=lambda r: r.get("createdAt") or "", reverse=True)
           if (kits.get(str(r["databaseId"])) or {}).get("verdict") and (windows or {}).get(str(r["databaseId"]))]
    newest = str(fin[0]["databaseId"]) if fin else None
    green = next((str(r["databaseId"]) for r in fin if kits[str(r["databaseId"])]["verdict"] == "green"), None)
    head = at_sha.get((status.get(newest) or {}).get("headSha", "")[:8], 0) if newest else 0
    cut = max([head] + [t for t, pr, _ in landed if newest and holder.get(pr) == newest])
    for t, pr, sha in sorted(landed, reverse=True):
        if now - t > LANDED_KEEP_S or len(out) >= TOKENS_MAX:
            break
        if pr in in_landing:
            continue
        rid = holder.get(pr)
        run, k = status.get(rid) or {}, kits.get(rid) or {}
        if t > cut:
            if rid and run.get("status") != "completed" and not k.get("verdict"):
                add(pr, "batch", "testing", "merge batch run %s" % rid, at=t, group="run %s" % rid)
            elif rid and run.get("status") == "completed" and not k.get("verdict"):
                add(pr, "merge", "landed", ("merge batch %s superseded (cancelled)" if run.get("conclusion") == "cancelled" else
                                            "merge batch %s ended without a verdict (tests skipped)") % rid, at=t)
            else:
                add(pr, "merge", "landed", "waits for the next merge batch", at=t)
        elif rid == newest and k.get("verdict") in ("red", "flaky"):
            nc = reds.kit_not_code(k)     # a red that is not a code fault is infra, never red
            v = "infra" if nc else k["verdict"]
            add(pr, "verdict", v, "%s merge batch %s%s" % (v, rid, " · " + nc if nc else ""), at=t, group="run %s" % rid)
        elif rid == green:
            add(pr, "release", "green", "green merge batch %s" % rid, at=t, group="run %s" % rid)
    return out


def web_job(job):
    j = str(job or "?")
    return j[5:] if j.startswith("task-") else j


def web_tokens(L, now, not_code=None, unconfirmed=None):
    """Web lands jobs, not PRs: L = web_remote landings part (queue, returns, last). The landing train is retired
    (land/trains not written)."""
    out, seen, labels = [], set(), {}
    if not L:
        return out

    def add(job, station, state, note="", word=None, at=None, group=None, extra=None):
        if job in seen:           # a job that landed again shows once, where its newest landing is
            return
        seen.add(job)
        out.append(dict({"key": "b" + str(job), "line": T("{web}"), "pr": None, "job": job,
                         "label": labels.get(job) or (("revert " + str(job)[-6:]) if str(job).startswith("auto-revert-")
                                                      else web_job(job)[:12]),
                         "title": job, "station": station, "state": state, "note": note, "word": word, "at": at,
                         "group": group}, **(extra or {})))
    for q in L.get("queue") or []:
        add(q.get("job"), "landing", "queued", "waits for its turn to land", at=q.get("time"))
    busy = {t["job"] for t in out}
    for r in L.get("returns") or []:
        if now - r["time"] < RETURN_KEEP_S and r["job"] not in busy:
            # rule R098: a readable name (culprit + "revert", never a cut id), plain words, a tone, a tip
            ex = {k: r[k] for k in ("say", "tone", "tip", "sha", "title") if r.get(k)}
            if r.get("label"):
                ex["label"] = r["label"]
            add(r["job"], "returned", "returned", r.get("say") or r.get("why") or "", word=r["word"], at=r["time"], extra=ex)
            busy.add(r["job"])
    running = {x["name"] for x in L.get("running") or []}
    green_b = red_b = None           # newest green and newest red batch: older landings have left the floor
    for x in L.get("last") or []:      # newest first
        if not x.get("time") or now - x["time"] > LANDED_KEEP_S or x.get("job") in busy:
            continue
        v, b = x.get("batch_verdict") or x.get("verdict"), x.get("batch")
        if x.get("label"):   # an automatic revert shows its culprit + "revert", never a cut job id
            labels[x["job"]] = x["label"]
        if b in running or v == "running":
            add(x["job"], "batch", "testing", "merge batch " + (b or "?"), at=x["time"], group=b)
        elif v == "green" and green_b in (None, b):
            green_b = b
            # Web ships from release receipts now; a green landing waits at Release, as App's do
            add(x["job"], "release", "green", "green merge batch " + (b or "?") + " · not shipped yet", at=x["time"], group=b)
        elif v in ("red", "flaky") and red_b in (None, b) and green_b is None:
            red_b = b
            nc = (not_code or {}).get(b) if v == "red" else None   # not a code fault -> infra
            un = (unconfirmed or {}).get(b) if v == "red" and not nc else None   # red, no culprit confirmed
            v = "infra" if nc else v
            add(x["job"], "verdict", v, "%s merge batch %s%s" % (v, b or "?", " · " + (nc or un) if nc or un else ""), at=x["time"], group=b)
        elif v in (None, "pending") and green_b is None and red_b is None:
            add(x["job"], "merge", "landed", "waits for the next merge batch", at=x["time"])
    return out


# ---------------- batch windows: running and last, with failures ----------------
def app_batches(runs, windows, kits, titles, owners, now, parse):
    """Running batch runs and the newest finished one with a verdict: window PRs, shards, verdict, failures, owner."""
    out = []
    finished_done = False
    for r in sorted(runs, key=lambda r: r.get("createdAt") or "", reverse=True):
        rid = str(r["databaseId"])
        k = kits.get(rid) or {}
        w = (windows or {}).get(rid)
        running = r["status"] != "completed" and not k.get("verdict")
        if not running and (finished_done or not k.get("verdict")):
            continue
        own = owners if owners and str(owners.get("run")) == rid else None
        out.append({"line": T("{app}"), "run": rid, "head": r["headSha"][:8], "state": "running" if running else k.get("verdict"),
                    "at": parse(k.get("red_at")) if k.get("red_at") else parse(r.get("createdAt")),
                    # the batch's own time (start -> verdict) for the one time rule (bar = time in the batch)
                    "start": parse(r.get("startedAt") or r.get("createdAt")), "queued": r["status"] in ("queued", "pending", "waiting"),
                    "end": None if running else (parse(k.get("red_at")) or parse(r.get("updatedAt"))),
                    "prs": [{"pr": p, "title": titles.get(p) or titles.get(str(p))} for p in ((w or {}).get("prs") or [])],
                    "window_known": bool(w), "failures": k.get("failures") or [], "flaky": k.get("flaky_specs") or [],
                    "reason": k.get("reason"), "owner": ", ".join(own["owners"]) if own and own.get("owners") else None,
                    "owner_known": bool(own), "owner_jobs": own.get("jobs") if own else None})
        if not running:
            finished_done = True
        if len(out) >= 4:
            break
    return out


# ---------------- episodes: one culprit through the return loop ----------------
STEP_LABEL = {"landed": "culprit landed", "red": "red merge batch", "bisect": "bisect", "checks": "pre-revert checks",
              "revert_pr": "revert PR opened", "taken": "taken by the lander", "revert_gate": "revert gate",
              "revert_landed": "undo landed",
              "sent_back": "back to its author", "relanded": "landed again", "green": "green merge batch"}


def _step(sid, at=None, end=None, state="wait", note="", branch="main"):
    return {"id": sid, "label": STEP_LABEL[sid], "at": at, "end": end, "state": state, "note": note, "branch": branch}


def reverted_back(outbox, ledger_rows, prmeta, now, parse):
    """PRs sent back to their author's agent by a revert (`LAND REVERTED app #N lane=task-X`, the CI admin alert or the
    project-chat message; one row per PR: the culprit and each dependent reverted with it). Each: {pr, lane, sha, at,
    reland: {pr, at, by} | None, back: still with its author (no reland, under BACK_KEEP_S)}.
    prmeta: {pr: {lane, reland_of}} from the PR list (head branch task-N, body `Reland-Of: #N`)."""
    rows = {}
    for o in outbox:
        m = REVERTED.search(o.get("text") or "")
        pr = o.get("pr") if o.get("alert") == "reverted" else None
        if not m and not pr:
            continue
        pr = int(m.group(1)) if m else int(pr)
        lane = (m.group(2) if m else None) or o.get("lane")
        km = re.search(r":([0-9a-f]{7,40})", o.get("key") or "")
        r = rows.setdefault(pr, {"pr": pr, "lane": lane, "sha": km.group(1)[:8] if km else None, "at": o.get("at"),
                                  "canary": "CANARY" in (o.get("text") or "")})
        r["at"] = min(r["at"] or 9e18, o.get("at") or 9e18)
        r["lane"] = r["lane"] or lane
        r["sha"] = r["sha"] or (km.group(1)[:8] if km else None)
    landed = sorted([x for x in ledger_rows if x.get("outcome") == "landed" and x.get("mergedAt") and x.get("kind") != "revert"],
                    key=lambda x: x["mergedAt"])
    out = []
    for r in sorted(rows.values(), key=lambda r: r["at"] or 0):
        r["reland"] = None
        for x in landed:
            t = parse(x["mergedAt"])
            if not t or t <= (r["at"] or 0) or x["pr"] == r["pr"]:
                continue
            meta = prmeta.get(x["pr"]) or prmeta.get(str(x["pr"])) or {}
            if meta.get("reland_of") == r["pr"]:
                r["reland"] = {"pr": x["pr"], "at": t, "by": "Reland-Of"}
                break
            if r["lane"] and meta.get("lane") == r["lane"]:
                r["reland"] = {"pr": x["pr"], "at": t, "by": "same lane"}
                break
        r["back"] = not r["reland"] and now - (r["at"] or 0) < BACK_KEEP_S
        out.append(r)
    return out


REVERTED = re.compile(T(r"LAND REVERTED {app} #(\d+)(?: lane=(\S+))?"))


def app_episodes(kits, revert_prs, ledger_rows, outbox, now, parse, back=None, parents=None):
    """kits: {run: kit} (kit_from_checks + head); revert_prs: {culprit sha8: PR or None};
    ledger_rows: [{pr, kind, mode, requestedAt, gateStartedAt, gateFinishedAt, mergedAt, outcome, verdictClass, mergeSha, why}];
    outbox: [{at, key, text}] the CI admin alerts. Revert-only (rule R080/R099): no fix-on-top branch."""
    landed_by_pr, landed_by_sha, revert_rows = {}, {}, {}
    for r in ledger_rows:
        if r.get("mergedAt") and r.get("outcome") == "landed":
            landed_by_pr[r["pr"]] = r
            if r.get("mergeSha"):
                landed_by_sha[r["mergeSha"][:8]] = r
        if r.get("kind") == "revert":
            revert_rows.setdefault(r["pr"], []).append(r)
    runs = sorted(kits.values(), key=lambda k: parse(k.get("red_at")) or 0)
    greens = reds.app_green_batches(runs, parse)
    by = {}
    for k in runs:
        b = k.get("bisect") or {}
        if k.get("verdict") != "red" or not b.get("culprits") or reds.kit_not_code(k):  # infra is never a case
            continue
        by.setdefault(b["culprits"][0], []).append(k)
    out = []
    for sha, ks in by.items():
        k = ks[0]
        red_at = parse(k.get("red_at"))
        b = k.get("bisect") or {}
        who = (b.get("who") or [{}])[0]
        crow = landed_by_sha.get(sha) or {}
        cpr = who.get("pr") or crow.get("pr")
        pr_info = revert_prs.get(sha) or None
        m = re.search(r"undo #(\d+)", (pr_info or {}).get("title") or "")
        if not cpr and m:
            cpr = int(m.group(1))
        if not crow and cpr:
            crow = landed_by_pr.get(cpr) or {}
        t0 = parse(crow.get("mergedAt"))
        bj = k.get("bisect_job") or {}
        steps = [_step("landed", t0, None, "done" if t0 else "nodata", "#%s merged" % cpr if cpr else "culprit PR: no data"),
                 _step("red", red_at, None, "done", "batch run %s · %s" % (k["run"], plural(k.get("specs"), "spec")))]
        b_end = parse(b.get("completed_at"))
        steps.append(_step("bisect", parse(bj.get("started_at")) or red_at, b_end, "done" if b_end else "now",
                           "culprit %s%s%s" % (("#%s " % cpr) if cpr else "", sha, (" · %s probes" % b["probes"]) if b.get("probes") is not None else "")))
        rc = k.get("revert_check") or {}
        rj = k.get("revert_job") or {}
        oc = next((o for o in rc.get("outcomes") or [] if o.get("culprit") == sha), (rc.get("outcomes") or [None])[0]) or {}
        c_end = parse(rc.get("completed_at")) or parse(rj.get("completed_at"))
        action = oc.get("action")
        c_note = {"prepare": "kit: open a revert PR", "escalate": "kit: no revert, a person decides"}.get(action, "kit: %s" % (action or "no data"))
        if oc.get("code"):
            c_note += " (%s)" % KIT_CODE.get(oc["code"], oc["code"])
        precheck = [o for o in outbox if (o.get("key") or "").startswith("revert-intake:") and o.get("pr_ref") in
                    {str((pr_info or {}).get("number")), str(oc.get("pr") or "")}]
        steps.append(_step("checks", parse(rj.get("started_at")) or b_end, c_end, "done" if c_end else ("now" if b_end else "wait"), c_note))
        rv_no = (pr_info or {}).get("number") or (oc.get("pr") if oc.get("url") else None)
        rv_rows = sorted(revert_rows.get(rv_no) or [], key=lambda r: r.get("requestedAt") or "")
        rv_row = next((r for r in rv_rows if r.get("outcome") == "landed"), rv_rows[-1] if rv_rows else {})
        opened = parse((pr_info or {}).get("created_at"))
        ending, fixed_at = "open", None
        if rv_no or action == "prepare":
            steps.append(_step("revert_pr", opened, None, "done" if opened or rv_no else "now", "#%s" % rv_no if rv_no else "", "revert"))
            taken = parse(rv_row.get("requestedAt"))
            pnote = ("precheck failed %s, taken on the next pass" % ", ".join(hm(o["at"]) for o in precheck)) if precheck else ""
            steps.append(_step("taken", taken, None, "done" if taken else ("now" if opened else "wait"), pnote or "front of the line", "revert"))
            gs, gf = parse(rv_row.get("gateStartedAt")), parse(rv_row.get("gateFinishedAt"))
            landed_at = parse(rv_row.get("mergedAt")) or parse((pr_info or {}).get("merged_at"))
            failed = rv_row.get("outcome") == "not-landed"            # the revert gate was red
            closed = not landed_at and not failed and (pr_info or {}).get("state") == "closed"   # closed by a person, never gated
            if closed and not taken:
                steps[-1].update(state="skip", note="closed before the lander took it")
            gstate = "done" if landed_at or (gf and not failed) else "failed" if failed else "skip" if closed else ("now" if gs else "wait")
            gnote = "gate green" if gstate == "done" else ("gate red: %s" % (rv_row.get("verdictClass") or "?")) if failed else \
                "" if closed else ("gate running" if gs else "")
            steps.append(_step("revert_gate", gs, gf, gstate, gnote, "revert"))
            steps.append(_step("revert_landed", landed_at, None, "done" if landed_at else ("skip" if failed or closed else "wait"),
                               ("#%s%s" % (rv_no, " · " + rv_row["mergeSha"][:7] if rv_row.get("mergeSha") else "")) if landed_at else ("revert PR closed" if failed or closed else ""), "revert"))
            if landed_at:
                ending, fixed_at = "reverted", landed_at
            elif failed:
                ending = "revert failed"
            elif closed:
                ending = "revert closed"
        else:
            for sid in ("revert_pr", "taken", "revert_gate", "revert_landed"):
                steps.append(_step(sid, None, None, "skip", "no revert PR" if sid == "revert_pr" else "", "revert"))
        # the second half of a revert: the culprit (and its dependents) back to the author's agent
        mine = [x for x in (back or []) if x["pr"] == cpr or (x.get("sha") and x["sha"] == sha)]
        home = next((x for x in mine if x["pr"] == cpr), mine[0] if mine else None)
        deps = [x["pr"] for x in mine if x is not home]
        if home:
            steps.append(_step("sent_back", home["at"], None, "done", "#%s to %s%s" % (home["pr"], home.get("lane") or "its author",
                               (" · with %s" % ", ".join("#%s" % d for d in deps)) if deps else ""), "back"))
        elif ending == "reverted":
            steps.append(_step("sent_back", None, None, "wait" if (red_at or 0) > REVERT_ONLY_AT - 3600 else "skip",
                               "", "back"))
        specs = [f[0] for f in (k.get("failures") or [])]
        green_at, green_run = reds.app_first_green(greens, ks[-1], parse, parents, fixed_at or 0)
        steps.append(_step("green", green_at, None, "done" if green_at else ("now" if fixed_at else "wait"),
                           "batch run %s" % green_run if green_run else ""))
        if home:
            rl = home.get("reland")
            steps.append(_step("relanded", rl["at"] if rl else None, None, "done" if rl else ("now" if home["back"] else "skip"),
                               ("#%s (%s)" % (rl["pr"], rl["by"])) if rl else ("with its author" if home["back"] else "aged out"), "back"))
        last_red = max(parse(x.get("red_at")) or 0 for x in ks)
        rv_landed = next((s_["at"] for s_ in steps if s_["id"] == "revert_landed" and s_["state"] == "done"), None)
        first_green, _ = reds.app_first_green(greens, ks[-1], parse, parents)
        reland = home.get("reland") if home and (home.get("reland") or {}).get("by") == "Reland-Of" else None
        expired_at = last_red + reds.OPEN_DAYS * 86400 if now - last_red >= reds.OPEN_DAYS * 86400 else None
        expired_by = "older than %d days" % reds.OPEN_DAYS
        closes = sorted((at, why) for at, why in ((rv_landed, "revert landed"), (first_green, "green batch"),
                                                    (reland.get("at") if reland else None, "relanded"),
                                                    (expired_at, expired_by)) if at)
        closed_at, closed_by = closes[0] if closes else (None, None)
        status = "fixed" if closes else case_status_k(steps, ending, action)
        if closed_by == expired_by:
            ending = "expired"
        elif closed_by == "relanded":
            ending = "relanded"
        out.append({"line": T("{app}"), "key": "k:" + sha, "status": status, "closed_at": closed_at, "closed_by": closed_by, "culprit": {"sha": sha, "pr": cpr, "job": who.get("job")},
                    "t0": t0, "red_at": red_at, "reds": len(ks), "last_red": last_red, "ending": ending,
                    "open": not closes, "steps": steps, "back": [{"pr": x["pr"], "lane": x.get("lane"), "at": x["at"],
                                                             "reland": x.get("reland"), "with_author": x["back"]} for x in mine],
                    "to_culprit_s": _d(b_end, t0), "to_fixed_s": _d(fixed_at, t0), "to_green_s": _d(green_at, t0),
                    "specs": specs, "failures": k.get("failures")})
    out.sort(key=lambda e: -(e["red_at"] or 0))
    return out


# rule R099: revert-only, so no fix on top. Cases kept in state.json from before keep their old words;
# this rewrites them once when they are shown.
_OLD_ENDING = {"fix forward": "already green", "revert failed, fix forward": "revert failed"}
_OLD_NOTE = {"fixed forward instead": "main already green, no revert", "revert refused: fix on top": "revert conflict"}
KIT_CODE = {"fixed-forward-or-flaky": "main already green or flaky"}   # the kit's own code -> plain words


def no_fix_on_top(e):
    """A stored case -> the same case without fix-on-top steps, words or fields."""
    e.pop("ff_then", None)
    e["steps"] = [s for s in e.get("steps") or [] if s.get("branch") != "ff"]
    for s in e["steps"]:
        s["note"] = _OLD_NOTE.get(s.get("note"), s.get("note"))
        for code, words in KIT_CODE.items():
            if s["note"]:
                s["note"] = s["note"].replace("(%s)" % code, "(%s)" % words)
    e["ending"] = _OLD_ENDING.get(e.get("ending"), e.get("ending"))
    if e.get("status") == "author fixing on top":
        e["status"] = ST_PERSON
    if e.get("closed_by") == "fixed on top":
        e["closed_by"] = "main already green"
    return e


# rule R097: one plain status per case row
ST_FINDING, ST_REVERTED, ST_PERSON, ST_FIXED = "finding culprit", "reverted, back with author", "a person decides", "fixed"
ST_REVERT_WAIT = "reverted, waiting for a green run"   # rule R105: a revert by hand; no pass seen yet


def case_status_k(steps, ending, action):
    """An open App case -> its plain status. Revert-only (rule R080/R099): a closed revert PR is a person's call."""
    st_ = {s["id"]: s for s in steps}
    if ending in ("revert failed", "revert closed", "needs a person") or action == "escalate":
        return ST_PERSON
    if ending == "reverted" or st_.get("revert_pr", {}).get("state") == "done":
        return ST_REVERTED
    if st_.get("checks", {}).get("state") != "done" or st_.get("bisect", {}).get("state") != "done":
        return ST_FINDING
    return ST_PERSON


def case_status_b(rv_state, bisect_done):
    """An open Web case -> its plain status."""
    if rv_state == "reverted by hand":
        return ST_REVERT_WAIT
    if rv_state == "refused":
        return ST_PERSON
    if rv_state in ("opened", "landed"):
        return ST_REVERTED
    return ST_PERSON if bisect_done else ST_FINDING


def _d(a, b):
    return int(a - b) if a and b else None


def hm(t):
    return config.local_time(t).strftime("%H:%M") if t else "—"


def plural(n, w):
    return "%s %s%s" % ("?" if n is None else n, w, "" if n == 1 else "s")


def web_episodes(bd_reds, data, now):
    """Web reds with a culprit (bisect lanes only), one per culprit commit; reverts are commits (no PRs)."""
    by = {}
    for r in sorted(bd_reds, key=lambda r: r["red_at"]):
        if r.get("measure") or not r.get("culprit") or r.get("not_code"):   # infra is never a case
            continue
        by.setdefault(r["culprit"]["sha"], []).append(r)
    land_at = data.get("culprit_landed") or {}
    out = []
    for sha, rs in by.items():
        r = rs[0]
        b, rv = r["bisect"], r["revert"] or {}
        t0 = land_at.get(sha)
        steps = [_step("landed", t0, None, "done" if t0 else "nodata", r["culprit"].get("job") or ""),
                 _step("red", r["red_at"], None, "done", "%s · %s" % (r["batch"][:40], plural(r.get("specs"), "spec"))),
                 _step("bisect", b.get("started_at") or r["red_at"], b.get("finished_at"), "done" if b.get("finished_at") else "now",
                       "culprit %s" % sha)]
        st_ = rv.get("state")
        fixed_at, ending = None, "open"
        steps.append(_step("checks", b.get("finished_at"), rv.get("at"), "done" if st_ not in (None, "none") else "wait",
                           "revert mode %s" % (data.get("mode") or "no data")))
        if st_ == "reverted by hand":
            steps += [_step("revert_pr", None, None, "skip", "reverted by hand", "revert"), _step("taken", None, None, "skip", "", "revert"),
                      _step("revert_gate", None, None, "skip", "", "revert"),
                      _step("revert_landed", rv.get("at"), None, "done", "%s undoes %s" % (rv.get("ref") or "?", rv.get("of") or "?"), "revert")]
            ending, fixed_at = "reverted", rv.get("at")
        elif st_ == "already green":   # the land tool stood the revert down: main was green again
            steps += [_step(x, None, None, "skip", "main already green, no revert" if x == "revert_pr" else "", "revert")
                      for x in ("revert_pr", "taken", "revert_gate", "revert_landed")]
            ending, fixed_at = "already green", rv.get("at")
        elif st_ == "refused":
            steps += [_step("revert_pr", rv.get("at"), None, "failed", rv.get("why") or "", "revert"),
                      _step("taken", None, None, "skip", "", "revert"), _step("revert_gate", None, None, "skip", "", "revert"),
                      _step("revert_landed", None, None, "skip", "a person decides", "revert")]
            ending = "needs a person"
        else:
            steps += [_step("revert_pr", rv.get("at") if st_ in ("opened", "landed") else None, None,
                            "done" if st_ in ("opened", "landed") else "wait", "revert commit " + (rv.get("ref") or ""), "revert"),
                      _step("taken", None, None, "skip" if st_ != "landed" else "done", "", "revert"),
                      _step("revert_gate", None, None, "skip" if st_ != "landed" else "done", "", "revert"),
                      _step("revert_landed", rv.get("landed_at") if st_ == "landed" else None, None,
                            "done" if st_ == "landed" else "wait", "", "revert")]
            if st_ == "landed":
                ending, fixed_at = "reverted", rv["landed_at"]
        is_open = any(x.get("case_open", x.get("open")) for x in rs)
        cl = sorted([x for x in rs if x.get("closed_at")], key=lambda x: x["closed_at"])
        closed_at, closed_by = (cl[-1]["closed_at"], cl[-1]["closed_by"]) if cl and not is_open else (None, rs[-1].get("closed_by") if not is_open else None)
        g = rs[-1].get("green_at")
        note, pa = "lane %s" % rs[-1].get("lane"), rs[-1].get("passed_at")
        if pa and rs[-1].get("passed_from") and (not g or pa <= g):   # the red specs went green first (tip job)
            g, note = pa, "red specs green in " + ", ".join(rs[-1]["passed_from"])
        steps.append(_step("green", g, None, "done" if g else ("now" if fixed_at else "wait"), note))
        out.append({"line": T("{web}"), "key": "b:" + sha, "culprit": r["culprit"], "t0": t0, "red_at": r["red_at"], "reds": len(rs),
                    "status": ST_FIXED if not is_open else case_status_b(st_, b.get("state") == "done"),
                    "closed_at": closed_at, "closed_by": closed_by,
                    "last_red": rs[-1]["red_at"], "ending": ending, "open": is_open,
                    "steps": steps,
                    "to_culprit_s": _d(b.get("finished_at"), t0), "to_fixed_s": _d(fixed_at, t0),
                    "to_green_s": _d(g, t0), "specs": [f[0] for f in (r.get("failures") or [])], "failures": r.get("failures")})
    out.sort(key=lambda e: -(e["red_at"] or 0))
    return out


# ---------------- honest numbers ----------------
def red_seconds(verdicts, since, now):
    """verdicts: [(t, 'red'|'green'|'flaky')] of one line, any order -> seconds red within [since, now]."""
    total, red_from = 0, None
    for t, v in sorted(verdicts):
        if v == "red" and red_from is None:
            red_from = t
        elif v in ("green", "flaky") and red_from is not None:
            total += max(0, min(t, now) - max(red_from, since))
            red_from = None
    if red_from is not None:
        total += max(0, now - max(red_from, since))
    return int(total)


def red_seconds_union(intervals, since, now):
    iv = sorted((max(a, since), min(b if b else now, now)) for a, b in intervals if (b or now) > since)
    total, cur = 0, None
    for a, b in iv:
        if b <= a:
            continue
        if cur and a <= cur[1]:
            cur[1] = max(cur[1], b)
        else:
            if cur:
                total += cur[1] - cur[0]
            cur = [a, b]
    if cur:
        total += cur[1] - cur[0]
    return int(total)


def web_red_intervals(obs, measure_lanes=()):
    """web obs [[t, lane, observation, bisect outcome, bisect finished]] -> red intervals per lane (bisect lanes only).
    A red whose bisect ended non-culprit (flaky, infra, stopped) ends at the bisect's end."""
    out, by = [], {}
    for t, lane, ob, outc, fin in sorted(obs, key=lambda x: x[0]):
        if lane in measure_lanes:
            continue
        by.setdefault(lane, []).append((t, ob, outc, fin))
    for lane, xs in by.items():
        start = None
        for t, ob, outc, fin in xs:
            if ob == "red" and start is None:
                start = t
                if outc and outc != "culprit" and fin:
                    out.append((start, fin))
                    start = None
            elif ob == "green" and start is not None:
                out.append((start, t))
                start = None
        if start is not None:
            out.append((start, None))
    return out


def median_s(v):
    v = [x for x in v if x is not None and x >= 0]
    return int(st.median(v)) if v else None


def p90_s(v):
    v = sorted(x for x in v if x is not None and x >= 0)
    return int(v[min(len(v) - 1, int(round(0.9 * (len(v) - 1))))]) if v else None


def green_numbers(now, landed, green_sha, bound=None):
    """rule R096: what green post-merge batches confirmed. landed: [(landed ts, commit)] of one project;
    green_sha: the newest commit a full post-merge batch passed (App: the newest kit-green batch head; Web: the
    `green` branch); bound: when that commit is not a landing in the list, the batch start (landings before it are in it).
    -> {"confirmed_today", "landed_today", "newest_at", "newest_ago_s", "sha"} or None (no green commit known)."""
    since = day_start(now)
    rows = sorted((t, str(c or "")) for t, c in landed if t)
    today = [t for t, _ in rows if t >= since]
    t_g = None
    if green_sha:
        g = green_sha.lower()
        t_g = next((t for t, c in reversed(rows) if c and (c.lower().startswith(g[:8]) or g.startswith(c.lower()[:8]))), None)
    if t_g is None and bound:
        t_g = max([t for t, _ in rows if t <= bound] or [None], key=lambda v: v or 0)
    if t_g is None:
        return None if not green_sha else {"confirmed_today": None, "landed_today": len(today), "newest_at": None,
                                            "newest_ago_s": None, "sha": green_sha[:7]}
    return {"confirmed_today": sum(1 for t in today if t <= t_g), "landed_today": len(today), "newest_at": t_g,
            "newest_ago_s": int(now - t_g), "sha": (green_sha or "")[:7] or None}


def pr_numbers(now, prs):
    """Count GitHub landings and measure time from PR open to merge."""
    since = day_start(now)
    today = [p for p in prs if p.get("mergedAt") and p["mergedAt"] >= since]
    rl = [p["mergedAt"] - p["createdAt"] for p in today if p.get("createdAt")]
    ages = [now - p["mergedAt"] for p in prs if p.get("mergedAt")]
    return {"landed_1h": sum(0 <= age < 3600 for age in ages),
            "landed_24h": sum(0 <= age < 86400 for age in ages), "landed_today": len(today),
            "ready_s": median_s(rl), "ready_p90_s": p90_s(rl), "n": len(rl), "red_s": None,
            "reverts": sum(1 for p in today if re.match(r"\s*revert\b", p.get("title") or "", re.I)),
            "green": None}


def numbers(now, k_landed_rows, k_verdicts, k_reverts_today, bd):
    """k_landed_rows: [(requested ts, merged ts, mode)]; k_verdicts: [(t, verdict)]; bd: web_remote answer or None.
    The ready-to-landed time includes every landing today, regardless of the land mode."""
    since = day_start(now)
    rl = [m - r for r, m, mode in k_landed_rows if m >= since and r]
    k = {"landed_1h": sum(1 for r, m, mode in k_landed_rows if now - m < 3600),
         "landed_today": sum(1 for r, m, mode in k_landed_rows if m >= since),
         "ready_s": median_s(rl), "ready_p90_s": p90_s(rl), "n": len(rl),
         "red_s": red_seconds(k_verdicts, since, now) if k_verdicts else None,
         "reverts": k_reverts_today}
    b = None
    if bd:
        L = bd.get("landings") or {}
        tms = L.get("times") or []
        el = L.get("elapsed_today") or []
        lanes = set(bd.get("bisect_lanes") or [])
        measure = {ln for _, ln, *_ in bd.get("obs") or [] if lanes and ln not in lanes}
        measure |= reds.retired_lanes(bd, now)   # a retired lane's last red is not red time any more
        b = {"landed_1h": sum(1 for t in tms if now - t < 3600), "landed_today": L.get("today", len(el)),
             "ready_s": median_s(el), "n": len(el),
             "red_s": red_seconds_union(web_red_intervals(bd.get("obs") or [], measure), since, now) if bd.get("obs") else None,
             "reverts": (bd.get("reverts_today") or {}).get("landed"),
             "red_lanes": sorted({ln for _, ln, *_ in bd.get("obs") or [] if ln and ln not in measure})}
    return {T("{app}"): k, T("{web}"): b, "since": hm(since)}
