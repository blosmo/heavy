"""Bisect and revert after a red post-merge batch: pure shaping for the page (no I/O; tests feed recorded data).

One red, both projects:
  {line, batch, head, lane, red_at, age_s, specs, owner, owner_known,
   bisect: {state queued|running|done|none|None, outcome, summary, started_at, finished_at, ran_s, window, left},
   culprit: {sha, pr, job} | None, revert: {state, ref, at, landed_at} (state None = no data),
   open, late, late_why, slow, to_culprit_s, to_revert_s}
Rules (same as the jobs on the page):
  late (red)   = an open red with no bisect started, or with no owner, after max(2 x the usual bisect start, 5 min);
                 never when every failure signature of the run has an owner (rule R133)
  slow (amber) = a bisect that runs over 2 x its usual run time
  open         = not closed, and red in the last OPEN_DAYS days, and (Web) its lane
                 still in use: a batch of that lane ran in the last LANE_LIVE_S, or the land tool's lane list names it;
                 a red on a retired lane is closed as "lane retired"
  closed       = (rule R097) the earliest of: the first qualifying green batch after it,
                 all its red specs pass again in a later batch, the revert landed (or Web: fixed on top), a
                 non-culprit bisect outcome (flaky, pre-existing, ...), or infra (the tool's own result: never a case);
                 closed_at / closed_by name it
  measure      = a red on a lane that has no bisect by design (Web full runs and manual runs, rule R133):
                 never open, never late, never in the bisect-and-revert loop; listed apart with failures and owners
"""
import json
import re
import landings
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

LATE_FACTOR, LATE_MIN_S, SLOW_FACTOR = 2, 300, 2
OPEN_DAYS = 3
# a lane is in use when a batch of it ran in the last 24 h (or the tool's lane list names it)
LANE_LIVE_S = 86400
# Bisect outcomes that close a red. "host-mismatch" and "infra" are not here any more: they
# only say the bisect could not confirm a culprit, so the red stays open until a later green batch or a revert.
RESOLVED = {"flaky", "pre-existing", "fixed-forward", "stopped"}
# A done bisect with one of these outcomes found the cause (or closed the red): no "unconfirmed" note.
CONFIRMED = RESOLVED | {"culprit"}


def native_host(h):
    """App kit host names: CloudVM machines are "cloudvm-app-..."; every other host (app-batch-mini2, ...) is native."""
    return not str(h).startswith("cloudvm-")


# the kit's infra class codes in plain words (the tooltip shows them)
INFRA_WORDS = {"receipt-missing": "a test machine sent no result", "runner-lost": "a test machine went away"}


def kit_not_code(k):
    """kit facts of one batch run -> why its red is not a code fault (the kit's own words), or None.

    grey "infra" only when the kit's own result is infra: the verdict is infrastructure, the
    red has no red spec but infrastructure entries (infra counts), or the revert step withheld the revert as
    fixed-forward-or-flaky and the red ran only on native hosts (run 43778950471), or the revert step says flaky.
    """
    v = (k or {}).get("verdict")
    if v in ("infra", "infrastructure"):
        cl = [INFRA_WORDS.get(c, c) for c in k.get("infra_classes") or []]
        return "test machine problem" + (" (%s)" % ", ".join(cl) if cl else "")
    if v != "red":
        return None
    if k.get("specs") == 0 and (k.get("infra_n") or 0) > 0:
        return "test machine problem: %d machine failure%s, no failed test" % (k["infra_n"], "" if k["infra_n"] == 1 else "s")
    outs = (k.get("revert_check") or {}).get("outcomes") or []
    if not outs:
        return None
    hosts = k.get("hosts") or []
    native = bool(hosts) and all(native_host(h) for h in hosts)
    why = []
    for o in outs:
        c = str(o.get("code") or "")
        if c == "flaky":
            why.append("flaky test")
        elif c == "fixed-forward-or-flaky" and native:
            why.append("flaky or fixed later; no revert")
        else:
            return None
    return "; ".join(sorted(set(why)))


def web_not_code(red):
    """Web red batch (web_remote row) -> why it is not a code fault (the land tool's own result), or None.

    only an infra result of the land tool: the batch's counts have infra but no red, or the batch waits on a
    landing art sync with status infra. The bisect outcome (host-mismatch, infra) never makes a red infra.
    """
    red = red or {}
    c = red.get("counts") or {}
    if (c.get("infra") or 0) > 0 and c.get("red") == 0:
        return "test machine problem: %d machine failure%s, no failed test" % (c["infra"], "" if c["infra"] == 1 else "s")
    if ((red.get("art_wait") or {}).get("status")) == "infra":
        return "art sync problem"
    return None


def unconfirmed(outcome):
    """A done bisect that could not confirm a culprit (host-mismatch, infra, unclear, ...) -> the short note, or None."""
    return "unconfirmed: bisect " + outcome if outcome and outcome not in CONFIRMED else None


def _i(x):
    return int(x) if x is not None else None


def close(r, at, why):
    """The one way to close an open red after finish(): a close always has its time (prs.red_open reads it)."""
    r["open"], r["late"], r["late_why"], r["slow"] = False, False, None, False
    r["closed_at"], r["closed_by"] = at, why


def finish(r, now, usual_start, usual_run, last_green_at):
    """Add age, open, closed_at, closed_by, late, slow and the two durations to one red.
    last_green_at: the first qualifying green batch after the red, or None."""
    b, rv = r["bisect"], r["revert"]
    r["age_s"] = int(now - r["red_at"])
    if b.get("started_at") and b["state"] == "running":
        b["ran_s"] = int(now - b["started_at"])
    elif b.get("started_at") and b.get("finished_at"):
        b["ran_s"] = int(b["finished_at"] - b["started_at"])
    else:
        b["ran_s"] = None
    # rule R097: each way a red closes, with its time; the earliest one names the close
    closes = []
    if b["state"] == "done" and (b.get("outcome") or "") in RESOLVED:
        closes.append((b.get("finished_at") or r["red_at"], "bisect: " + {"fixed-forward": "main already green"}.get(b["outcome"], b["outcome"])))
    if (rv or {}).get("state") == "landed":
        closes.append((rv.get("landed_at") or r["red_at"], "revert landed"))
    elif (rv or {}).get("state") == "already green":
        closes.append((rv.get("landed_at") or rv.get("at") or r["red_at"], "main already green"))
    if r.get("not_code"):
        closes.append((r["red_at"], "infra"))
    if last_green_at is not None and last_green_at > r["red_at"]:
        closes.append((last_green_at, "green batch"))
        r["green_at"] = last_green_at
    if r.get("passed_at") and r["passed_at"] > r["red_at"]:
        closes.append((r["passed_at"], "red specs pass again"))
    closes.sort(key=lambda x: x[0])
    if (rv or {}).get("state") == "reverted by hand":   # a pass after a revert by hand: fixed by that revert
        closes = [(t, "fixed (reverted)" if why in ("green batch", "red specs pass again") and t >= (rv.get("at") or 0) else why)
                  for t, why in closes]
    r["closed_at"], r["closed_by"] = closes[0] if closes else (None, None)
    if not closes and r["age_s"] >= OPEN_DAYS * 86400:
        r["closed_at"], r["closed_by"] = r["red_at"] + OPEN_DAYS * 86400, "older than %d days" % OPEN_DAYS
    r["open"] = not closes and r["age_s"] < OPEN_DAYS * 86400 and not r.get("measure")
    r["case_open"] = r["open"]   # the case rule; summary() may close the red row (newer red) but not its case
    target = max(LATE_FACTOR * (usual_start or 0), LATE_MIN_S)
    why = []
    if r["open"] and r["age_s"] > target:
        if b["state"] in ("queued", "none") or (b["state"] is None and r.get("line") == T("{web}")):
            why.append("no bisect after %d m" % (target // 60))
        if r.get("owner_known") and not r.get("owner") and (rv or {}).get("state") not in ("in gate", "queued"):
            why.append("no owner")
    if r.get("owners_all"):      # every failure has an owner: a person has it, so it is not late (rule R133)
        why = []
    r["late"], r["late_why"] = bool(why), " · ".join(why) or None
    r["slow"] = bool(b["state"] == "running" and usual_run and b["ran_s"] and b["ran_s"] > SLOW_FACTOR * usual_run)
    r["usual_bisect_s"] = _i(usual_run)
    r["to_culprit_s"] = _i(b["finished_at"] - r["red_at"]) if b.get("outcome") == "culprit" and b.get("finished_at") else None
    r["to_revert_s"] = _i(rv["landed_at"] - r["red_at"]) if rv and rv.get("landed_at") else None
    if r["to_revert_s"] is not None and r["to_revert_s"] < 0:   # the revert of this culprit landed before this red
        r["to_revert_s"], r["revert_before_red"] = None, True
    return r


NO_BISECT_NAMES = re.compile(r"^(full-run-|full-marker-)")


def owner_fields(owners, run):
    """Watcher table (latest red run only) -> owner, owner_known, owners_all for one red."""
    known = bool(owners and str(owners.get("run")) == str(run))
    if not known:
        return {"owner": None, "owner_known": False, "owners_all": False, "owner_jobs": None}
    return {"owner": ", ".join(owners.get("owners") or []) or None, "owner_known": True,
            "owners_all": bool(owners.get("signatures")) and owners.get("owned") == owners.get("signatures"),
            "owner_jobs": owners.get("jobs")}


# ---------------- Web (land tool files, read locally on linuxbox by web_remote.py) ----------------
def _web_revert(red, hand=None):
    """revert state from batch-state reverts[] and the auto-revert ledger; no record -> 'none' once the bisect is done.
    hand: a revert by hand on main of a commit in the culprit's landing (server.web_hand_reverts)."""
    led = sorted(red.get("ledger") or [], key=lambda x: x.get("time") or 0)
    landed = [x for x in led if x["kind"] == "landed"]
    if landed:
        x = landed[-1]
        return {"state": "landed", "ref": (x.get("revert") or "")[:8] or None, "at": x["time"], "landed_at": x["time"]}
    if hand:   # rule R105: it does not close the red; its red specs must pass again first
        return {"state": "reverted by hand", "ref": hand["sha"][:10], "of": hand.get("of"), "at": hand["at"], "landed_at": hand["at"]}
    outs = [x.get("outcome") for x in red.get("reverts") or []]
    if any(o in ("fixed-forward",) for o in outs) or any(x["kind"] == "fixed-forward" for x in led):
        t = max([x["time"] for x in led if x["kind"] == "fixed-forward"] or [None], key=lambda v: v or 0)
        return {"state": "already green", "ref": None, "at": t, "landed_at": t}   # the land tool stood the revert down
    if any(o == "fix-on-top" for o in outs):   # the old kind for a revert conflict; revert-only (rule R080/R099)
        return {"state": "refused", "why": "revert conflict", "ref": None, "at": None, "landed_at": None}
    prep = [x for x in led if x["kind"] in ("prepared", "revert-attempt")]
    esc = [x for x in led if x["kind"] == "escalated"]
    if (prep or any(o in ("prepared", "already prepared") for o in outs)) and not (esc and prep and esc[-1]["time"] > prep[-1]["time"]):
        return {"state": "opened", "ref": (prep[-1].get("revert") or "")[:8] or None if prep else None,
                "at": prep[-1]["time"] if prep else None, "landed_at": None}
    if esc or any(o in ("escalated", "already escalated") for o in outs):
        return {"state": "refused", "why": stop_why(esc[-1].get("reason") if esc else None), "reason": esc[-1].get("reason") if esc else None,
                "ref": None, "at": esc[-1]["time"] if esc else None, "landed_at": None}
    if any(o == "error" for o in outs):
        return {"state": "refused", "why": "revert error", "ref": None, "at": None, "landed_at": None}
    return {"state": "none", "ref": None, "at": None, "landed_at": None}


def stop_why(reason):
    """The land tool's escalation reason -> plain words: "revert conflict in a/b/c.json" -> "conflict in c.json"."""
    m = re.match(r"revert conflict in (\S+)", reason or "")
    if m:
        return "conflict in " + m.group(1).rsplit("/", 1)[-1]
    return str(reason)[:80] if reason else "a person decides"


def _culprit_web(red):
    """The bisect summary "culprit job J SHA S (title) for ...; job J2 SHA S2 (...)" -> the first culprit, its title, and
    how many more it named."""
    s = red.get("summary") or ""
    m = re.search(r"culprit job (\S+) SHA ([0-9a-f]{7,40})(?: \(([^)]*)\))?", s)
    if m:
        return {"sha": m.group(2)[:8], "pr": None, "job": m.group(1), "title": m.group(3),
                "more": max(0, len(re.findall(r"\bSHA [0-9a-f]{7,40}", s)) - 1)}
    for x in red.get("reverts") or []:
        if x.get("culprit"):
            return {"sha": x["culprit"][:8], "pr": None, "job": None}
    return None


def retired_lanes(data, now):
    """Web lanes no longer in use: no batch of the lane in the last LANE_LIVE_S and not in the tool's lane list.
    No lane data (older web_remote, read error) -> no lane is retired."""
    last = data.get("lane_last")
    if not last:
        return set()
    conf = set(data.get("lanes_config") or [])
    return {ln for ln, t in last.items() if ln not in conf and now - (t or 0) > LANE_LIVE_S}


def newer_tip(head, previous, parents):
    """A strict descendant on the landing writer's parent chain."""
    seen = {head}
    while (head := parents.get(head)) and head not in seen:
        if head == previous:
            return True
        seen.add(head)
    return False


WEB_FULL_LANES = {"unit", "core", "full"}
COVERAGE_WAIT = "no later full run of this kind"


def web_requires_full(red):
    lane, sha = red.get("lane"), red.get("sha") or ""
    tip_red = lane == "unit" and re.fullmatch(r"[0-9a-f]{40}", sha) and red["name"] == "tip-" + sha
    return lane in WEB_FULL_LANES and not tip_red


def covering_green(candidates, after, failed_head, failed_specs, parents):
    if not failed_specs:
        return None, None
    failed = set(failed_specs)
    return next(((at, name) for at, head, name, passed in candidates
                 if at > after and failed.issubset(passed) and newer_tip(head, failed_head, parents)), (None, None))


def web_first_green(data, red):
    t, lane = red["time"], red.get("lane")
    if lane in WEB_FULL_LANES:
        if not web_requires_full(red):
            return None, None
        return covering_green((data.get("full_greens") or {}).get(lane, []), t, red.get("sha"),
                              red.get("failed_specs"), data.get("landing_parents") or {})
    for o in data.get("greens") or []:
        if o[0] > t and o[1] in (lane, "full"):
            return o[0], None
    for o in data.get("obs") or []:
        if o[0] > t and o[2] == "green" and o[1] in (lane, "full"):
            return o[0], None
    lg = data.get("last_green") or {}
    later = [x for x in (lg.get(lane), lg.get("full")) if x and x > t]
    return (min(later), None) if later else (None, None)


def web_passed_at(red):
    """web_remote spec_pass {spec: first later green time} -> the time all red specs passed again, or None.
    red_specs: the count of red specs (spec_pass lists only those that passed)."""
    sp, n = red.get("spec_pass"), red.get("red_specs")
    if not isinstance(sp, dict) or not n or len(sp) < n or not all(sp.values()):
        return None
    return max(sp.values())


def app_green_batches(kits, parse):
    return sorted((parse(k["red_at"]), k["head"], k["run"], set(k["full_passed"]))
                  for k in kits if k.get("verdict") == "green" and k.get("red_at") and k.get("head")
                  and k.get("full_passed"))


def app_first_green(candidates, red, parse, parents, after=0):
    failures = {row[0] for row in red.get("failures") or []}
    at = _ts(red.get("red_at"), parse)
    if at is None or len(failures) != red.get("specs"):
        return None, None
    return covering_green(candidates, max(at, after), red.get("head"), failures, parents or {})


def tip_greens(proof, sha):
    """one tip job's tip-result.json (land.zsh --tip-proof, run by tip_job.py) -> the spec names it shows green,
    in the batch result names: fault:N (faults.cases status pass), formal:NAME (models status green), boot:boot-smoke.
    A tip gate runs only its selection, so a spec it did not run is not green. Wrong sha -> nothing."""
    if not isinstance(proof, dict) or proof.get("sha") != sha:
        return set()
    out = set()
    f = proof.get("faults")
    if isinstance(f, dict) and f.get("sha") in (None, sha):
        out |= {"fault:%s" % c["id"] for c in f.get("cases") or [] if isinstance(c, dict) and c.get("status") == "pass" and c.get("id") is not None}
    m = proof.get("models")
    if isinstance(m, dict):
        out |= {"formal:" + k for k, v in m.items() if isinstance(v, dict) and v.get("status") == "green"}
    if isinstance(proof.get("boot_smoke"), dict) and proof["boot_smoke"].get("passed") is True:
        out.add("boot:boot-smoke")
    return out


def merge_tip_passes(data, tips):
    """tips: [(time, sha, {green spec names})] from the tool's tip jobs -> each red's spec_pass gets the first tip after the
    red where a red spec is green (if earlier than its batch pass); spec_src names the record ("tip <sha8>" or "batch")."""
    tips = sorted(tips)
    for red in data.get("reds") or []:
        names = red.get("red_spec_names")
        if not names:
            continue
        sp = red.get("spec_pass") if isinstance(red.get("spec_pass"), dict) else {}
        src = {s: "batch" for s in sp}
        for t, sha, greens in tips:
            if t <= red["time"]:
                continue
            for s in names:
                if s in greens and (s not in sp or t < sp[s]):
                    sp[s], src[s] = t, "tip " + sha[:8]
        red["spec_pass"], red["spec_src"] = sp, src


def web_reds(data, now):
    """web_remote.py answer -> reds (oldest first)."""
    u = data.get("usual") or {}
    owners = data.get("owners")
    out = []
    blanes = set(data.get("bisect_lanes") or [])
    retired = retired_lanes(data, now)
    for red in data.get("reds") or []:
        st = red.get("bisect")
        if st == "done" or red.get("finished") or red.get("outcome"):   # an outcome means the bisect ended
            state = "done"
        elif st == "running" or red.get("started"):
            state = "running"
        elif red.get("queued"):
            state = "queued"
        else:
            state = "none"
        fails = red.get("failures")
        measure = bool(NO_BISECT_NAMES.match(red["name"])) or (bool(blanes) and red.get("lane") not in blanes)
        r = {"line": T("{web}"), "batch": red["name"], "head": (red.get("sha") or "")[:8], "lane": red.get("lane"),
             "red_at": red["time"], "specs": red.get("specs") if red.get("specs") is not None else (len(fails) if fails else None),
             "failures": fails, "measure": measure,
             "bisect": {"state": state, "outcome": red.get("outcome"), "summary": red.get("summary") or None,
                        "started_at": red.get("started"), "finished_at": red.get("finished"),
                        "window": red.get("window") or None, "left": None},
             "culprit": _culprit_web(red),
             "revert": _web_revert(red, (data.get("hand_reverts") or {}).get(((_culprit_web(red) or {}).get("sha") or "")[:8]))
             if state == "done" else {"state": "none", "ref": None, "at": None, "landed_at": None},
             "not_code": web_not_code(red),
             "unconfirmed": unconfirmed(red.get("outcome")) if state == "done" else None}
        r.update(owner_fields(owners, red["name"]))
        if measure:
            r["bisect"]["state"] = "by design"
        requires_full = web_requires_full(red)
        r["passed_at"] = None if requires_full else web_passed_at(red)
        if r["passed_at"] and red.get("spec_src"):   # which records showed the red specs green
            r["passed_from"] = sorted(set(red["spec_src"].values()))
        green_at, green_run = web_first_green(data, red)
        r = finish(r, now, u.get("bisect_start_s"), u.get("bisect_run_s"), green_at)
        if green_run:
            r["green_run"] = green_run
        if requires_full and r["open"]:
            r["coverage_wait"] = COVERAGE_WAIT
        if r["lane"] in retired:
            r["lane_retired"] = True
            if r["open"]:
                close(r, now, "lane retired")
                r["case_open"] = False
        out.append(r)
    return out


# ---------------- App (ci-kit check runs on the batch run, revert PR, land ledger) ----------------
def _json(s):
    try:
        return json.loads(s or "")
    except ValueError:
        return None


def kit_from_checks(run_id, checks):
    """GitHub check runs of one batch run (jobs and ci-kit/* checks) -> kit facts for that run.

    checks: [{name, status, conclusion, started_at, completed_at, summary, text, details_url}] (output fields flat).
    """
    rid = str(run_id)
    mine = [c for c in checks if rid in (c.get("details_url") or "") or rid in (c.get("summary") or "")
            or rid in (c.get("text") or "")]
    by = {}
    for c in mine:
        by.setdefault(c["name"], c)
    k = {"run": rid, "verdict": None, "red_at": None, "specs": None, "reason": None,
         "bisect_job": None, "bisect": None, "revert_job": None}
    verdicts = (c for c in mine if c["name"] == "ci-kit/verdict/batch")
    v = next((c for c in verdicts if not isinstance(payload := _json(c.get("text")), dict)
              or payload.get("run") is None or str(payload["run"]) == rid), None)
    t = None
    if not (v and v.get("status") == "completed"):
        # a later batch run on the same head replaces the verdict check; the bisect check of this run keeps a
        # copy of this run's verdict (its text "verdict"). The time is then the bisect check's start (seconds later).
        b0 = by.get("ci-kit/bisect/batch")
        bv = (_json((b0 or {}).get("text")) or {}).get("verdict") if b0 else None
        if isinstance(bv, dict) and str(bv.get("run")) == rid and bv.get("verdict"):
            k["verdict"], k["red_at"], k["verdict_from"] = bv["verdict"], b0.get("started_at"), "ci-kit/bisect/batch"
            t = bv
    if v and v.get("status") == "completed":
        summary = (_json(v.get("summary")) or {}) if (v.get("summary") or "").startswith("{") else {}
        k["verdict"] = summary.get("verdict") or {"success": "green", "failure": "red", "neutral": "flaky"}.get(v.get("conclusion"))
        k["red_at"] = v.get("completed_at")      # the time of the verdict (red or not)
        t = _json(v.get("text"))
        if k["verdict"] == "green":
            k["full_passed"] = []
            if (summary.get("kind") == "full" and summary.get("lane") == "batch"
                    and isinstance(t, dict) and str(t.get("run")) == rid):
                k["full_passed"] = kit_passed_specs(rid, mine)
    if k["verdict"]:
        if isinstance(t, dict) and isinstance(t.get("redSpecs"), list):
            k["specs"], k["reason"] = len(t["redSpecs"]), t.get("reason")
            fl = t.get("failures") if isinstance(t.get("failures"), dict) else {}
            k["failures"] = [[sp, [str(x)[:140] for x in ((fl.get(sp) or {}).get("tests") or [])][:3],
                              len((fl.get(sp) or {}).get("tests") or [])] for sp in t["redSpecs"][:8]]
            k["flaky_specs"] = [str(x)[:100] for x in (t.get("flakySpecs") or [])][:8]
            k["infra_classes"] = [str(x)[:40] for x in (t.get("infraClasses") or [])][:4]
            k["infra_n"] = len(t.get("infrastructure") or []) if isinstance(t.get("infrastructure"), list) else 0
            k["hosts"] = [str(x)[:60] for x in (t.get("hosts") or [])][:12]   # native-only reds
        elif v:
            m = re.search(r'"redSpecs":\[(.*?)\]', v.get("text") or "")
            if m:
                k["specs"] = len(re.findall(r'"[^"]+"', m.group(1)))
    for name, key in (("bisect", "bisect_job"), ("revert", "revert_job")):
        j = by.get(name)
        if j:
            k[key] = {"status": j.get("status"), "conclusion": j.get("conclusion"),
                      "started_at": j.get("started_at"), "completed_at": j.get("completed_at")}
    b = by.get("ci-kit/bisect/batch")
    if b:
        s = _json(b.get("summary")) or {}
        k["bisect"] = {"status": s.get("status"), "culprits": [c[:8] for c in s.get("culprits") or []],
                       "title": b.get("title"), "completed_at": b.get("completed_at"), "probes": s.get("probes")}
        bt = _json(b.get("text"))
        cl = ((bt or {}).get("culprits") or {}) if isinstance(bt, dict) else {}
        if isinstance(cl, dict):
            k["bisect"]["who"] = [{"sha": str(c.get("sha") or "")[:8], "pr": c.get("pr"), "job": c.get("job")}
                                  for c in (cl.get("culprits") or []) if isinstance(c, dict)][:3]
    rv = by.get("ci-kit/revert/batch")
    if rv:
        s = _json(rv.get("summary")) or {}
        k["revert_check"] = {"completed_at": rv.get("completed_at"), "title": rv.get("title"),
                             "outcomes": [{"culprit": str(o.get("culprit") or "")[:8], "action": o.get("action"), "code": o.get("code"),
                                           "pr": o.get("pr"), "url": o.get("url")} for o in (s.get("outcomes") or []) if isinstance(o, dict)][:3]}
    return k


def _ts(s, parse):
    return parse(s) if s else None


def kit_passed_specs(run, checks):
    """Passing specs from the most recent published attempt of each shard of this run."""
    parts = {}
    for check in checks:
        if not check["name"].startswith("ci-kit/shard/batch/") or check.get("status") != "completed":
            continue
        info = _json(check.get("summary"))
        if not isinstance(info, dict) or str(info.get("run")) != run or info.get("lane") != "batch":
            continue
        part, attempt = info.get("part"), info.get("attempt", 1)
        if isinstance(part, str) and type(attempt) is int and (part not in parts or attempt > parts[part][0]):
            parts[part] = attempt, _json(check.get("text"))
    return sorted({row[0] for _, rows in parts.values() if isinstance(rows, list)
                   for row in rows if isinstance(row, list) and len(row) >= 2
                   and isinstance(row[0], str) and row[1] == "passed"})


def app_reds(kits, revert_prs, ledger_reverts, land, now, parse, merge_pr=None, owners=None, parents=None):
    """kits: {run id: kit_from_checks(...)} (with "head"); revert_prs: {culprit sha8: GitHub PR or None};
    ledger_reverts: {pr: ledger row}; land: the page's land object (active / queued PR numbers); parse: ISO -> ts."""
    act = {p["pr"] for p in (land or {}).get("active") or []}
    que = {p["pr"] for p in (land or {}).get("queued") or []}
    runs = sorted(kits.values(), key=lambda k: _ts(k.get("red_at"), parse) or 0)
    greens = app_green_batches(runs, parse)
    starts, durs = [], []
    for k in runs:
        bj = k.get("bisect_job") or {}
        s, e = _ts(bj.get("started_at"), parse), _ts(bj.get("completed_at"), parse)
        if k["verdict"] == "red" and s and k.get("red_at"):
            starts.append(max(0, s - _ts(k["red_at"], parse)))
        if bj.get("conclusion") == "success" and s and e:
            durs.append(e - s)
    med = lambda v: sorted(v)[len(v) // 2] if v else None
    usual_start, usual_run = med(starts), med(durs)
    out = []
    for k in runs:
        if k["verdict"] != "red" or not k.get("red_at"):
            continue
        red_at = _ts(k["red_at"], parse)
        bj, bc = k.get("bisect_job"), k.get("bisect")
        if bc and bc.get("status") == "done":
            state = "done"
        elif bj and bj.get("status") == "in_progress":
            state = "running"
        elif bj and bj.get("status") in ("queued", "waiting", "pending"):
            state = "queued"
        elif bj and bj.get("status") == "completed":
            state = "done" if bj.get("conclusion") == "success" else "none"
        else:
            state = None                                   # no data yet
        culprits = (bc or {}).get("culprits") or []
        outcome = None
        if state == "done":
            outcome = "culprit" if culprits else ((bc or {}).get("title") or "no culprit")
        culprit = {"sha": culprits[0], "pr": (merge_pr or {}).get(culprits[0]), "job": None, "more": len(culprits) - 1} if culprits else None
        rv = {"state": "none" if state == "done" else None, "ref": None, "at": None, "landed_at": None}
        pr = revert_prs.get(culprits[0]) if culprits else None
        if pr:
            m = re.search(r"undo #(\d+)", pr.get("title") or "")
            if m and culprit:
                culprit["pr"] = int(m.group(1))
            n, led = pr["number"], ledger_reverts.get(pr["number"]) or {}
            landed = pr.get("merged_at") or led.get("mergedAt")
            if landed:
                rv = {"state": "landed", "at": _ts(pr.get("created_at"), parse), "landed_at": _ts(landed, parse)}
            elif n in act:
                rv = {"state": "in gate", "at": _ts(pr.get("created_at"), parse), "landed_at": None}
            elif n in que:
                rv = {"state": "queued", "at": _ts(pr.get("created_at"), parse), "landed_at": None}
            elif pr.get("state") == "closed" or led.get("outcome") == "not-landed":
                rv = {"state": "refused", "why": "gate red" if led.get("outcome") == "not-landed" else "PR closed",
                      "at": _ts(pr.get("created_at"), parse), "landed_at": None}
            else:
                rv = {"state": "opened", "at": _ts(pr.get("created_at"), parse), "landed_at": None}
            rv["ref"] = "#%d" % n
        elif culprits and culprits[0] in revert_prs:          # looked up: no revert PR for this culprit
            rv = {"state": "none", "ref": None, "at": None, "landed_at": None}
        elif culprits:
            rv = {"state": None, "ref": None, "at": None, "landed_at": None}
        r = {"line": T("{app}"), "batch": "batch run " + k["run"], "head": (k.get("head") or "")[:8], "lane": "batch",
             "red_at": red_at, "specs": k.get("specs"), "failures": k.get("failures"),
             "bisect": {"state": state, "outcome": outcome, "summary": (bc or {}).get("title"),
                        "started_at": _ts((bj or {}).get("started_at"), parse),
                        "finished_at": _ts((bc or {}).get("completed_at") or ((bj or {}).get("completed_at") if state == "done" else None), parse),
                        "window": None, "left": None},
             "culprit": culprit, "revert": rv, "run": k["run"], "not_code": kit_not_code(k),
             "unconfirmed": ("unconfirmed: no culprit" if outcome != "culprit" else None) if state == "done" else None}
        r.update(owner_fields(owners, k["run"]))
        green_at, green_run = app_first_green(greens, k, parse, parents)
        r = finish(r, now, usual_start, usual_run, green_at)
        if green_run:
            r["green_run"] = green_run
        if r["open"]:
            r["coverage_wait"] = COVERAGE_WAIT
        out.append(r)
    return out, {"bisect_start_s": usual_start, "bisect_run_s": usual_run}


def dur(s):
    s = max(0, int(s or 0))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d m" % (s // 60)
    return "%d h %d m" % (s // 3600, s % 3600 // 60)


def test_file(spec):
    """A red spec -> its file name: "unit:tests/a/b.mjs" -> "b.mjs", "guard:node scripts/c.mjs" -> "c.mjs"; a spec that
    names no file ("check:pairing-ui", "fault:11") stays as it is."""
    s = str(spec)
    rest = s.split(":", 1)[1] if re.match(r"[a-z]+:\S", s) else s
    last = rest.split()[-1] if rest.split() else rest
    return last.rsplit("/", 1)[-1] if ("/" in last or "." in last) else s


def tests_text(r, first=3):
    """The failing tests of a red: the first 3 file names, then "+N" (N counts every red spec, also those cut off)."""
    names = list(dict.fromkeys(test_file(f[0]) for f in r.get("failures") or [] if f and f[0]))
    total = max(r.get("specs") or 0, len(names))
    if not names:
        return None
    return ", ".join(names[:first]) + (" +%d" % (total - first) if total > first else "")


REVERT_WORDS = {None: "revert: no data", "none": "no revert yet", "in gate": "revert PR %s in its gate",
                "queued": "revert PR %s queued to land", "landed": "reverted, waiting for a green run",
                "reverted by hand": "reverted by hand, waiting for a green run", "already green": "fix landed (fixed forward)"}


def path_words(r):
    """One red -> where it is on the return path, in plain words (rule R139):
    "red 41 m · bisect running" -> "revert a change open" -> "reverted, green again after 1 h 58 m", or
    "fix landed (fixed forward)", or "revert stopped: conflict in <file>"."""
    b, v = r.get("bisect") or {}, r.get("revert") or {}
    if not r.get("open"):
        why, t = r.get("closed_by"), r.get("closed_at")
        green = r.get("green_at")
        if why in ("revert landed", "fixed (reverted)") or (v.get("state") in ("landed", "reverted by hand") and why in ("green batch", "red specs pass again")):
            return ("reverted, green again after " + dur(green - r["red_at"])) if green else "reverted after " + dur((t or r["red_at"]) - r["red_at"])
        if why in ("main already green", "bisect: fixed-forward") or v.get("state") == "already green":
            return "fix landed (fixed forward)"
        if why in ("green batch", "red specs pass again") and t:
            return "green again after " + dur(t - r["red_at"])
        if why == "infra":
            return "test machine problem"
        return why or "closed"
    if not r.get("culprit"):
        st = b.get("state")
        step = {None: "bisect: no data", "none": "no bisect yet", "queued": "bisect queued", "running": "bisect running",
                "by design": "no bisect on this lane"}.get(st) or "bisect done: " + (b.get("outcome") or "no culprit")
        return "red %s · %s" % (dur(r.get("age_s")), step)
    st = v.get("state")
    if st == "refused":
        return "revert stopped: " + (v.get("why") or "a person decides")
    if st == "opened":
        ref = v.get("ref")
        return ("revert PR %s open" % ref) if ref and ref.startswith("#") else "revert %s being landed" % (ref or "prepared")
    w = REVERT_WORDS.get(st, "revert " + str(st))
    return w % (v.get("ref") or "") if "%s" in w else w


def story(r):
    """WHO and WHAT of one red for the Verdict and Revert stages: {who, title, path, tests}."""
    c = r.get("culprit") or {}
    who = None
    if c:
        who = "culprit " + ("#%s" % c["pr"] if c.get("pr") else str(c.get("sha") or "?")) + (" +%d" % c["more"] if c.get("more") else "")
    r["story"] = {"who": who, "title": c.get("title"), "path": path_words(r), "tests": tests_text(r)}
    return r


def culprit_titles(rows, titles):
    """App reds: each culprit PR gets its title ({pr: title}, the server's titles_fetch: the 100 PRs updated last)."""
    for r in rows:
        if (r.get("culprit") or {}).get("pr"):
            r["culprit"]["title"] = titles.get(r["culprit"]["pr"])
    return rows


def summary(reds_by_line, now, keep=10):
    """Per line: open reds (newest first) and the last `keep` reds (newest first)."""
    out = {}
    for line, reds in reds_by_line.items():
        if reds is None:
            out[line] = None
            continue
        measure = sorted([r for r in reds if r.get("measure")], key=lambda r: -r["red_at"])
        newest = sorted([r for r in reds if not r.get("measure")], key=lambda r: -r["red_at"])
        # A newer OPEN red on the same lane is the lane's state now, so the older red is not open any more. A newer red
        # that is already closed (infra, flaky, pre-existing) says nothing about the older one (audit F5).
        newer_open = {}
        for r in newest:
            if r["lane"] in newer_open and r["open"]:
                close(r, newer_open[r["lane"]], "newer red on the same lane")
            elif r["open"]:
                newer_open[r["lane"]] = r["red_at"]
        for r in newest + measure:
            story(r)
        out[line] = {"open": [r for r in newest if r["open"]], "last": newest[:keep],
                     # reds closed only because their lane is retired (Post-merge History), not cut by `keep`
                     "retired": [r for r in newest if r.get("closed_by") == "lane retired" and r["age_s"] < OPEN_DAYS * 86400][:5],
                     "measure": [r for r in measure if r["age_s"] < OPEN_DAYS * 86400][:5]}
    return out
