"""What a post-merge batch tests, and the recent landings: pure shaping (no I/O; tests feed recorded data).

App: a batch run tests the commit at its head; its window is every PR that landed after the head of the
previous batch run, up to and including its own head (land ledger: pr, mergeSha, mergedAt).
Web: a batch lists its window itself (batch-state "rows" = landing commits; landings.jsonl names the job).
A crate on a station is one test job (a shard), never a PR.
"""
import re
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

# Web post-merge batch kinds, by batch name (one list; batch-state.json, batches/<name>.md, landing rows).
# "core" replaces the earlier feature browser batches and daily full browser run.
WEB_KINDS = [
    (r"^core-core-[0-9a-f]{12}$", "core"),
    (r"^release-core-[0-9a-f]{16}-\d+$", "core release certification"),
    (r"^feature-", "feature browser batch"),
    (r"^full-run-", "daily full browser run"),
    (r"^full-marker-", "full browser marker"),
    (r"^cohort-", "browser batch retry"),
    (r"^release-browser-", "release browser"),
    (r"^unit-unit-", "unit"),
    (r"^tip-", "tip check"),
    (r"^hotfix-", "hotfix"),
]


def web_kind(name):
    for pat, kind in WEB_KINDS:
        if re.search(pat, name or ""):
            return kind
    return "other"


def app_windows(runs, landed, parse):
    """runs: GitHub batch runs [{databaseId, headSha, createdAt}]; landed: [(merged ts, pr, mergeSha)].
    -> {run id: {"head", "base", "prs": [pr, ...] oldest first} or None when the head is not a landing}."""
    at = {sha[:8]: (t, pr) for t, pr, sha in landed if sha}
    order = sorted(runs, key=lambda r: parse(r["createdAt"]))
    out, prev = {}, None
    for r in order:
        head = r["headSha"][:8]
        h = at.get(head)
        base = prev
        if h is None:
            out[str(r["databaseId"])] = None
        else:
            lo = at.get(base, (None,))[0] if base else None
            prs = [pr for t, pr, sha in sorted(landed) if t <= h[0] and (lo is None or t > lo)]
            if lo is None:          # no earlier batch head in the ledger: only the head PR is certain
                prs = [h[1]]
            out[str(r["databaseId"])] = {"head": head, "base": base, "prs": prs}
        if base != head:
            prev = head
    return out


def holder_of(pr_time, runs_windows, kits):
    """The batch run whose window holds a landing, with the kit verdict when known."""
    for rid, w in runs_windows.items():
        if w and pr_time[1] in w["prs"]:
            return rid, (kits.get(rid) or {}).get("verdict")
    return None, None


def run_state(rid, by_id, kits):
    """One batch run -> green / red / flaky (ci-kit verdict), running, cancelled (superseded), skipped (finished, no
    verdict) or None (not read)."""
    k, r = kits.get(rid) or {}, by_id.get(rid)
    if k.get("verdict"):
        return k["verdict"]
    if r is None:
        return ("skipped" if k.get("final") else "running") if k else None
    if r.get("status") != "completed":
        return "running"
    return "cancelled" if r.get("conclusion") == "cancelled" else "skipped"


def tested_by(rid, runs, kits):
    """The run that tests a landing (including superseded runs): a cancelled (superseded) run hands its PRs to the
    next newer run that was not cancelled; it tests a later head of main, so it holds them. -> (run id or None, state)."""
    by_id = {str(r["databaseId"]): r for r in runs or []}
    st = run_state(rid, by_id, kits)
    if st != "cancelled":
        return rid, st
    order = sorted(runs, key=lambda r: r.get("createdAt") or "")
    me = by_id[rid].get("createdAt") or ""
    for r in order:
        nid = str(r["databaseId"])
        if (r.get("createdAt") or "") > me and run_state(nid, by_id, kits) != "cancelled":
            return nid, run_state(nid, by_id, kits)
    return None, "next"


def run_end(rid, runs, ts):
    """When a batch run gave its verdict: the finish time of a completed run, else None (still running)."""
    for r in runs or []:
        if str(r.get("databaseId")) == str(rid) and r.get("status") == "completed" and r.get("updatedAt"):
            return ts(r["updatedAt"])
    return None


def app_last(landed, windows, kits, titles, n=20, runs=None, ts=None):
    """Last n App landings, newest first: pr, title, at, batch run, verdict ('next batch' when none yet).
    With runs: state of its own run, the run that tests it (tested_by; differs when its own run was superseded) and
    that run's state (tested_state)."""
    out = []
    for t, pr, sha in sorted(landed, reverse=True)[:n]:
        rid, v = holder_of((t, pr), windows, kits)
        k = kits.get(rid) or {}
        if rid and v is None:      # a finished run without a ci-kit verdict skipped its tests; a run not read yet: no data
            v = "no verdict: tests skipped" if k.get("final") else ("running" if k else None)
        x = {"pr": pr, "title": titles.get(pr), "at": t, "sha": (sha or "")[:8], "batch": rid, "verdict": v}
        if runs is not None:
            if rid:
                by, st = tested_by(rid, runs, kits)
                x.update(state=run_state(rid, {str(r["databaseId"]): r for r in runs}, kits), tested_by=by, tested_state=st)
                if ts and by:
                    x["tested_at"] = run_end(by, runs, ts)
            else:
                x.update(state="next", tested_by=None, tested_state="next")
        out.append(x)
    return out


def shards(jobs):
    """GitHub jobs of a App batch run -> (done, total) of its test shards ("tests (i)")."""
    t = [j for j in jobs if (j.get("name") or "").startswith("tests (")]
    return sum(1 for j in t if j.get("status") == "completed"), len(t)


def groups(land):
    """Land requests that share a group -> {group: [pr, ...]} (active, queued and held)."""
    g = {}
    for k in ("active", "queued", "held"):
        for p in (land or {}).get(k) or []:
            if p.get("group"):
                g.setdefault(p["group"], []).append(p["pr"])
    return {k: sorted(set(v)) for k, v in g.items()}


# A named-tip batch run's headSha is the workflow commit, not the tested commit. The tested
# commit is the full SHA in the run title "Batch (ci-kit) batch <sha>". Today's kit puts the same SHA in both, so this
# preserves the workflow commit in workflowHeadSha.
_NAMED = re.compile(r"Batch \(ci-kit\) batch ([0-9a-f]{40})")


def tested_heads(runs):
    """runs: gh run list rows with displayTitle. Sets headSha to the tested commit (in place); returns runs."""
    for r in runs or []:
        m = _NAMED.fullmatch((r.get("displayTitle") or "").strip())
        if m and r.get("headSha") != m.group(1):
            r["workflowHeadSha"], r["headSha"] = r.get("headSha"), m.group(1)
    return runs


def covering_run(merge_sha, runs, kits, first_parent):
    """Newest finished, verdict-bearing batch whose first-parent path contains merge_sha."""
    if not merge_sha:
        return None
    targets = {merge_sha.lower(), merge_sha[:8].lower()}
    candidates = []
    for run in runs or []:
        rid = str(run.get("databaseId"))
        verdict = (kits.get(rid) or {}).get("verdict")
        if run.get("status") != "completed" or not verdict:
            continue
        head = (run.get("headSha") or "").lower()
        seen = set()
        while head and head not in seen:
            if head in targets or head[:8] in targets:
                candidates.append((run.get("createdAt") or "", rid, verdict))
                break
            seen.add(head)
            head = (first_parent or {}).get(head) or (first_parent or {}).get(head[:8])
    if not candidates:
        return None
    _, rid, verdict = max(candidates)
    return rid, verdict


def batch_results(runs, parse, verdict_of, finished_of=lambda run: None):
    """Finished runs with a verdict and their measured start and end."""
    full = {}
    for run in runs:
        verdict = verdict_of(run)
        finished = finished_of(run)
        if finished is None and run.get("status") == "completed":
            finished = parse(run.get("updatedAt"))
        if verdict and finished is not None and run.get("headSha"):
            rid = str(run["databaseId"])
            full[rid] = {"run": rid, "head": run["headSha"].lower(), "verdict": verdict,
                         "started_at": parse(run.get("startedAt")), "finished_at": finished}
    return full


def first_batch_by_merge(windows, results, parents, merges):
    """Use explicit members or a recorded first-parent path to prove coverage."""
    by_sha = {sha.lower(): pr for pr, (sha, _) in merges.items() if sha}
    covered = {}
    for run, result in sorted(results.items(), key=lambda item: item[1]["finished_at"]):
        members = set((windows.get(run) or {}).get("prs", []))
        head, seen = result["head"], set()
        while head and head not in seen:
            seen.add(head)
            pr = by_sha.get(head) or by_sha.get(head[:8])
            if pr is not None:
                members.add(pr)
            head = parents.get(head) or parents.get(head[:8])
        for pr in members & merges.keys():
            if pr not in covered and merges[pr][1] <= result["finished_at"]:
                covered[pr] = result
    return covered


def batch_history(land, process, merged_prs, reds_data, options, *,
                  cutoff, runs_by_project, app_landings, app_titles, app_parents, kits, parse):
    app, web = T("{app}"), T("{web}")
    web_merges = {r["sha"][:12]: r for r in ((land.get(web) or {}).get("last") or []) if r.get("sha")}
    not_code = (reds_data or {}).get("not_code", {})
    reverted = {(app, r["pr"]) for r in process.get("back", []) if r.get("at")}
    for case in process.get("episodes", []):
        if any(s.get("id") == "revert_landed" and s.get("state") == "done" for s in case.get("steps", [])):
            culprit = case.get("culprit") or {}
            if culprit.get("pr"):
                reverted.add((case["line"], culprit["pr"]))
            if culprit.get("sha"):
                reverted.add((case["line"], culprit["sha"][:8]))
    history = []
    for project in options:
        if not project["batch"]:
            continue
        line = project["id"]
        pulls = {p["number"]: p for p in (merged_prs.get(line) or {}).get("rows", ())
                 if p["number"] is not None and p["mergedAt"] >= cutoff}
        if line == app:
            for merged, pr, sha in app_landings:
                if merged >= cutoff:
                    pulls.setdefault(pr, {"mergedAt": merged, "sha": sha, "title": app_titles.get(pr) or ""})
        if not pulls:
            continue
        runs = runs_by_project.get(line, ())

        def verdict_of(run):
            rid = str(run["databaseId"])
            if not_code.get(line, {}).get(rid):
                return "infra"
            if line == app:
                return (kits.get(rid) or {}).get("verdict")
            return {"success": "green", "failure": "red"}.get(run.get("conclusion"))

        def finished_of(run):
            return parse((kits.get(str(run["databaseId"])) or {}).get("red_at")) if line == app else None

        results = batch_results(runs, parse, verdict_of, finished_of)
        windows = app_windows(runs, app_landings, parse) if line == app else {}
        merges = {pr: (p.get("sha") or "", p["mergedAt"]) for pr, p in pulls.items()}
        covering = first_batch_by_merge(windows, results, app_parents if line == app else {}, merges)
        for pr, pull in pulls.items():
            merged, sha = pull["mergedAt"], (pull.get("sha") or "").lower()
            result = covering.get(pr)
            if line == web and (native := web_merges.get(sha[:12])) and native.get("batch_at") and native.get("batch_verdict"):
                if native["batch_at"] >= merged and (not result or native["batch_at"] < result["finished_at"]):
                    name = native["batch"]
                    result = {"run": name, "verdict": "infra" if not_code.get(line, {}).get(name) else native["batch_verdict"],
                              "started_at": None, "finished_at": native["batch_at"]}
            if not result or result["finished_at"] < merged:
                continue
            verdict = result["verdict"]
            if verdict == "red" and ((line, pr) in reverted or (line, sha[:8]) in reverted):
                verdict = "reverted"
            elif line == app and verdict == "red":
                culprits = ((kits.get(result["run"]) or {}).get("bisect") or {}).get("culprits") or []
                if sha[:8] in {c[:8].lower() for c in culprits}:
                    verdict = "culprit"
            start = result["started_at"]
            if start is not None and start > result["finished_at"]:
                start = None
            history.append({"line": line, "pr": pr, "title": pull["title"], "at": merged,
                            "started_at": max(merged, start) if start is not None else None,
                            "finished_at": result["finished_at"], "outcome": verdict, "run": result["run"]})
    return sorted(history, key=lambda row: (-row["at"], row["line"], row["pr"]))
