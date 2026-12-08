"""Web reds, read-only, from the local land files on linuxbox.

All files are local; nothing is read over SSH.

Reads these files of the Web land tool and the watcher, and prints one JSON object:
  land/batch-state.json            batches: verdict (observation), sha, lane, time, bisect fields, reverts
  land/batches/<name>.md           only for reds of the last DAYS days: count of red spec rows
  land/batches/<name>/result.json  failing specs and which specs later greens passed
  tests/browser-core.json          core inventory at the tested commit, from the local Git objects
  land/land-invocations.jsonl (last 1 MB)  land calls that did not push (gate-failed, rebase-conflict, error)
  cloudvm-router-watch/ci-health.json.app-failures.json   owner per App failure signature (latest red run)
  land/batches/<name>/bisect.md    only for those reds: size of the bisect window
  land/auto-revert-ledger.jsonl    revert records (prepared / revert-attempt / landed / escalated with its reason / fixed-forward) per batch
  land/auto-revert.json            revert mode (auto / confirm)
  cloudvm-router-watch/ci-health.json.web-failures.json   owner per failure signature (latest red run only)
  land/landings.jsonl              landings: time, job, sha, lane (the units Web lands; it has no PRs)
  land/turns.json                  the landing queue ("queue")
Reads commit subjects from local Git objects for the return rows. No absolute paths or player data leave this script.
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
from functools import lru_cache
from itertools import islice
import json
import os
import re
import statistics as st
import subprocess
import sys
import time
import weakref

import factory_config as config
import landings
import reds
import shape
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)
import file_checkpoint

LAND = config.WEB_LAND
OWNERS = str(config.WEB_FAILURE_OWNERS) if config.WEB_FAILURE_OWNERS else None


class LandingTail:
    def __init__(self):
        self.clear()

    def clear(self):
        self.path = None
        self.checkpoint = None
        self.rows = []
        self.parents = {}

    def refresh(self, path):
        with open(path, "rb") as f:
            stat, seen = file_checkpoint.observe(f)
            if path != self.path or not file_checkpoint.resumable(f, stat, self.checkpoint or {}):
                self.clear()
            offset = self.checkpoint["offset"] if self.checkpoint else 0
            f.seek(offset)
            while offset < stat.st_size:
                line = f.readline(stat.st_size - offset)
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                try:
                    row = json.loads(line)
                    if isinstance(row, dict) and isinstance(row.get("sha"), str) and row["sha"] and row.get("job"):
                        landing = landing_row(row)
                        if row.get("parent_tip"):
                            self.parents[row["sha"]] = row["parent_tip"]
                        self.rows.append(landing)
                except (ValueError, TypeError, AttributeError, RecursionError):
                    continue
            self.path, self.checkpoint = path, file_checkpoint.checkpoint(f, stat, seen, offset)


def landing_row(row):
    elapsed = row.get("elapsed_seconds")
    landing = {"time": ts(row.get("time")), "job": str(row["job"])[:60], "sha": row["sha"][:12],
               "parent": re.sub(r"[^0-9a-f]", "", str(row.get("parent_tip") or ""))[:12] or None,
               "elapsed": float(elapsed) if isinstance(elapsed, (int, float)) else None,
               "lane": row.get("lane"), "verdict": row.get("verdict"),
               "batch_observation": row.get("batch_observation"), "core_observation": row.get("core_observation")}
    observations = row.get("batch_observations")
    if isinstance(observations, dict) and observations:
        name, observation = max(observations.items(), key=lambda item: str((item[1] or {}).get("time") or ""))
        if safe_name(name):
            observation = observation or {}
            landing["obs"] = {"batch": name, "status": observation.get("status"), "time": ts(observation.get("time"))}
    if REVERT_JOB.fullmatch(landing["job"]):
        reverts = row.get("reverts") if isinstance(row.get("reverts"), list) else []
        proof = REVERT_PROOF.search(str(row.get("proof") or ""))
        culprit = re.sub(r"[^0-9a-f]", "", str(reverts[0] if reverts else proof.group(1) if proof else ""))[:7]
        landing["label"] = (culprit + " revert") if culprit else "revert " + landing["sha"][:7]
    return landing


def ts(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() if s else None
    except ValueError:
        return None


def safe_name(n):
    return re.fullmatch(r"[\w.+-]{1,120}", n or "") is not None


def red_rows(name):
    try:
        with open(os.path.join(LAND, "batches", name + ".md"), encoding="utf-8", errors="replace") as f:
            return sum(1 for line in f if re.match(r"\|\s*[^|]+\|\s*red\s*\|", line))
    except OSError:
        return None


class Specs(dict):
    """spec -> verdict of one receipt. Equal maps are one shared object while any cached summary holds it."""
    __slots__ = ("__weakref__",)
    _shared = weakref.WeakValueDictionary()

    @classmethod
    def shared(cls, specs):
        try:
            key = hash(frozenset(specs.items()))
        except TypeError:
            return cls(specs)
        kept = cls._shared.get(key)
        if kept is not None and kept == specs:
            return kept
        specs = cls._shared[key] = cls(specs)
        return specs


@dataclass(frozen=True)
class ResultSummary:
    sha: str | None
    verdict: str | None
    row_count: int
    passed: tuple
    failed: tuple
    specs: dict
    failures: tuple

    @classmethod
    def from_receipt(cls, receipt):
        sha, verdict = receipt.get("sha"), receipt.get("verdict")
        rows = receipt.get("results") or []
        passed, failed, specs, failures = set(), set(), {}, []
        for row in rows:
            spec, status = row.get("spec"), row.get("verdict")
            if not spec:
                continue
            spec = sys.intern(spec) if isinstance(spec, str) else spec
            status = sys.intern(status) if isinstance(status, str) else status
            specs[str(spec)] = status
            if status == "green" and row.get("sha", sha) == sha:
                passed.add(spec)
            if status in ("red", "inherited"):
                failed.add(spec)
            if status not in ("green", "skipped", "cached") and len(failures) < 8:
                tests = row.get("failures") or []
                names = tuple(str(test).split("::", 1)[-1][:140] for test in islice(tests, 3))
                failures.append((str(spec)[:100], names, len(tests)))
        return cls(sha, verdict, len(rows), tuple(sorted(passed)), tuple(sorted(failed)), Specs.shared(specs), tuple(failures))


def result_stamp(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class WebCache:
    def __init__(self, land):
        self.land = land
        self.landings = LandingTail()
        self.results = {}

    def prune(self, batches):
        for name in self.results.keys() - batches.keys():
            del self.results[name]

    def result(self, name):
        path = os.path.join(self.land, "batches", name, "result.json")
        try:
            seen = time.time_ns()
            stamp = result_stamp(os.stat(path))
            cached = self.results.get(name)
            if cached is not None and cached[0] == stamp and max(stamp[3:]) + file_checkpoint.RACY_NS <= cached[1]:
                return cached[2]
            with open(path, encoding="utf-8", errors="replace") as f:
                try:
                    receipt = json.load(f)
                except ValueError:
                    receipt = None
                unchanged = stamp == result_stamp(os.fstat(f.fileno()))
        except OSError:
            self.results.pop(name, None)
            return None
        summary = ResultSummary.from_receipt(receipt) if isinstance(receipt, dict) else None
        if unchanged:
            self.results[name] = stamp, seen, summary
        else:
            self.results.pop(name, None)
        return summary


def owners_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            o = json.load(f)
    except (OSError, ValueError):
        return None
    sig = [s for s in o.get("signatures") or [] if isinstance(s, dict)]

    def who(s):  # owner is a name, or {owner, plan, expires, note}
        w = s.get("owner")
        if isinstance(w, dict):
            return (str(w.get("owner") or "")[:40] or None, str(w.get("plan") or "")[:160] or None)
        return (str(w)[:40] if w else None, None)
    return {"run": str(o.get("run")) if o.get("run") is not None else None, "at": ts(o.get("at")),
            "owners": sorted({who(s)[0] for s in sig if who(s)[0]}),
            "signatures": len(sig), "owned": sum(1 for s in sig if who(s)[0]),
            "jobs": [[str(s.get("job") or "")[:100], who(s)[0], who(s)[1]] for s in sig][:12]}


def window(name):
    """(rows in the bisect window, bisect.md present)"""
    try:
        with open(os.path.join(LAND, "batches", name, "bisect.md"), encoding="utf-8", errors="replace") as f:
            text = f.read(200000)
    except OSError:
        return None
    m = re.search(r"## Window\n(.*?)(\n## |\Z)", text, re.S)
    if not m:
        return None
    return sum(1 for line in m.group(1).splitlines() if re.match(r"\|\s*\d+\s*\|", line))


@lru_cache(maxsize=1)
def web_cache(land):
    return WebCache(land)


def read(days=7):
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    today = config.local_time(now).date()
    out = {"at": now, "reds": [], "last_green": {}, "usual": {}, "mode": None, "owners": None, "err": [],
           "bisect_lanes": [], "obs": [], "reverts_today": {"landed": 0},
           # newest batch time per lane (any verdict), so the server can tell a lane in use from a retired one.
           # lanes_config: the land tool's own lane list; the live tool has none (lanes are literals in batcher.py,
           # cadence.py and handoff_scheduler.py, and batcher.py still names the retired "feature" lane), so None.
           "lane_last": {}, "lanes_config": None, "greens": []}
    try:
        with open(os.path.join(LAND, "batch-state.json"), encoding="utf-8") as f:
            batches = json.load(f).get("batches") or {}
    except (OSError, ValueError) as e:
        out["err"].append("batch-state.json: " + type(e).__name__)
        batches = {}
    cache = web_cache(LAND)
    cache.prune(batches)
    get_result = lru_cache(maxsize=None)(cache.result)
    starts, runs = [], []
    blanes = set()
    for name, b in batches.items():
        t = ts(b.get("time"))
        if t:
            lane = b.get("lane") or "?"
            out["lane_last"][lane] = max(out["lane_last"].get(lane, 0), t)
        if b.get("bisect") or b.get("bisect_queued") or b.get("bisect_started"):
            blanes.add(b.get("lane") or "?")
        if t and t > now - 36 * 3600 and b.get("observation") in ("red", "green") and safe_name(name):
            out["obs"].append([t, b.get("lane"), b.get("observation"), b.get("bisect_outcome"), ts(b.get("bisect_finished"))])
        if b.get("observation") == "green" and t:
            lane = b.get("lane") or "?"
            out["last_green"][lane] = max(out["last_green"].get(lane, 0), t)
            if t > now - days * 86400:
                out["greens"].append([t, lane])
        q, s, e = ts(b.get("bisect_queued")), ts(b.get("bisect_started")), ts(b.get("bisect_finished"))
        if q and s and s >= q:
            starts.append(s - q)
        if s and e and e >= s:
            runs.append(e - s)
    out["bisect_lanes"] = sorted(blanes)
    out["obs"].sort()
    out["greens"].sort()
    out["usual"] = {"bisect_start_s": st.median(starts) if starts else None, "bisect_start_n": len(starts),
                    "bisect_run_s": st.median(runs) if runs else None, "bisect_run_n": len(runs)}
    ledger, today_culprits = {}, {}
    out["reverts_today_rows"] = {"landed": 0}   # ledger rows (red batches), for the tooltip
    try:
        with open(os.path.join(LAND, "auto-revert-ledger.jsonl"), encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if (r.get("kind") == "landed" and (landed_at := ts(r.get("time")))
                        and config.local_time(landed_at).date() == today):
                    # rule R096: one breaking commit can make two red batches (a core and a tip batch);
                    # count each breaking commit once
                    cs = r.get("culprits") if isinstance(r.get("culprits"), list) else []
                    key = str(r.get("culprit") or (cs[0] if cs else "") or r.get("batch") or "")[:12]
                    seen = today_culprits.setdefault(r["kind"], set())
                    if key not in seen:
                        seen.add(key)
                        out["reverts_today"][r["kind"]] += 1
                    out["reverts_today_rows"][r["kind"]] += 1
                if r.get("kind") in ("prepared", "revert-attempt", "landed", "escalated", "fixed-forward") and r.get("batch"):
                    ledger.setdefault(r["batch"], []).append({"kind": r["kind"], "time": ts(r.get("time")),
                                                              "culprit": r.get("culprit"), "revert": r.get("revert"),
                                                              "job": r.get("job"), "reason": str(r.get("reason") or "")[:200] or None})
    except OSError as e:
        out["err"].append("auto-revert-ledger.jsonl: " + type(e).__name__)
    try:
        with open(os.path.join(LAND, "auto-revert.json"), encoding="utf-8") as f:
            out["mode"] = json.load(f).get("mode")
    except (OSError, ValueError):
        pass
    out["owners"] = owners_file(OWNERS) if OWNERS else {}
    if out["owners"] is None:
        out["err"].append(T("{web}-failures.json: not readable"))
    out[T("{app}_owners")] = owners_file(OWNERS.replace(T("{web}-failures"), T("{app}-failures"))) if OWNERS else {}
    cut = now - days * 86400
    for name, b in batches.items():
        t = ts(b.get("time"))
        if b.get("observation") != "red" or not t or t < cut or not safe_name(name):
            continue
        m = re.search(r"specs ([^;]*);", b.get("event_text") or "")
        specs = red_rows(name)
        if specs is None and m:
            specs = len([x for x in m.group(1).split(",") if x.strip()])
        result = get_result(name)
        out["reds"].append({
            "name": name, "sha": b.get("sha"), "lane": b.get("lane"), "time": t,
            "specs": specs, "bisect": b.get("bisect"),
            "failures": [[spec, list(tests), count] for spec, tests, count in result.failures] if result else None,
            "queued": ts(b.get("bisect_queued")), "started": ts(b.get("bisect_started")),
            "finished": ts(b.get("bisect_finished")), "outcome": b.get("bisect_outcome"),
            "summary": (b.get("bisect_summary") or "")[:200], "confirmed": b.get("confirmed_observation"),
            # the land tool's own infra result (counts, landing art sync status) decides "infra"
            "counts": {k: b["counts"].get(k) for k in ("green", "red", "infra")} if isinstance(b.get("counts"), dict) else None,
            "art_wait": {"status": b["art_wait"].get("status")} if isinstance(b.get("art_wait"), dict) else None,
            "window": window(name),
            "reverts": [{"culprit": (r.get("culprit") or "")[:12], "outcome": r.get("outcome"),
                         "revert": (r.get("revert") or "")[:12] or None} for r in b.get("reverts") or []],
            "ledger": [dict(r, culprit=(r.get("culprit") or "")[:12], revert=(r.get("revert") or "")[:12] or None)
                       for r in ledger.get(name, [])],
        })
    out["reds"].sort(key=lambda r: r["time"])
    out["full_greens"] = full_green_batches(out["reds"], batches, get_result)
    spec_pass(out["reds"], batches, cut, get_result)
    landings_part(out, batches, now, cache.landings)
    tips = os.path.join(LAND, "tip-jobs")
    try:
        with os.scandir(tips) as entries:
            tip_jobs = sum(entry.is_dir() for entry in entries)
    except OSError as e:
        out["err"].append("tip-jobs: " + type(e).__name__)
        tip_jobs = 0
    out["source_counts"] = {"batches": len(batches), "landings": out["landings"]["n_read"], "tip_jobs": tip_jobs}
    return out


@lru_cache(maxsize=512)
def core_inventory(repo, head):
    """The core suite at the tested tip, independent of any selection or quarantine."""
    if not repo or not re.fullmatch(r"[0-9a-f]{40}", head):
        return frozenset()
    git = subprocess.run(["git", "-C", repo, "show", head + ":tests/browser-core.json"],
                         capture_output=True, text=True, check=True, timeout=5)
    paths = json.loads(git.stdout)
    if not isinstance(paths, (list, dict)) or not all(isinstance(path, str) and path for path in paths):
        return frozenset()
    return frozenset("core:" + path for path in paths)


def full_green_batches(red_rows, batches, get_result):
    oldest = {}
    for red in red_rows:
        if reds.web_requires_full(red):
            oldest[red["lane"]] = min(red["time"], oldest.get(red["lane"], red["time"]))
            result = get_result(red["name"])
            if (result.sha if result else None) == red.get("sha"):
                red["failed_specs"] = list(result.failed) if result else []
    greens = {}
    for name, batch in batches.items():
        lane, head = batch.get("lane"), batch.get("sha")
        if (lane not in oldest or batch.get("observation") != "green" or batch.get("done") is not True
                or not head or not safe_name(name) or (at := ts(batch.get("time"))) is None or at <= oldest[lane]):
            continue
        full = (batch.get("selection") or {}).get("full")
        if lane == "full":
            if batch.get("full_completion", full) is not True:
                continue
        elif landings.web_kind(name) != lane or full is False or (lane == "unit" and full is not True):
            continue
        receipt = get_result(name)
        if not receipt or receipt.sha != head or receipt.verdict != "green":
            continue
        if lane == "core":
            try:
                expected = core_inventory(config.WEB_CHECKOUT, head)
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            if not receipt.passed or receipt.row_count != len(receipt.passed) or set(receipt.passed) != expected:
                continue
        greens.setdefault(lane, []).append((at, head, name, list(receipt.passed)))
    for candidates in greens.values():
        candidates.sort()
    return greens


def spec_pass(red_rows, batches, cut, get_result, keep=20):
    """rule R097: per red, its red specs (red_specs: count) and for each the first later batch on the same
    lane or a full batch where it is green (spec_pass: {spec: time}). More than `keep` red specs: not followed."""
    later = sorted((ts(b.get("time")) or 0, n, b.get("lane")) for n, b in batches.items()
                   if (ts(b.get("time")) or 0) >= cut and safe_name(n))
    for red in red_rows:
        if reds.web_requires_full(red):
            continue
        result = get_result(red["name"])
        if not result or not result.specs:
            continue
        mine = [s for s, v in result.specs.items() if v not in ("green", "skipped", "cached")]
        red["red_specs"] = len(mine)
        if not mine or len(mine) > keep:
            continue
        red["red_spec_names"] = mine   # the server adds passes from the tip jobs (tip-jobs/, on linuxbox)
        got = {}
        for t, n, lane in later:
            if t <= red["time"] or lane not in (red.get("lane"), "full"):
                continue
            candidate = get_result(n)
            for s in mine:
                if s not in got and candidate and candidate.specs.get(s) == "green":
                    got[s] = t
            if len(got) == len(mine):
                break
        red["spec_pass"] = got


def landings_part(out, batches, now, tail=None):
    """Recent landings, the turn queue, and which batch holds each landing (for the batch and merge panels)."""
    tail = LandingTail() if tail is None else tail
    try:
        tail.refresh(os.path.join(LAND, "landings.jsonl"))
    except OSError as e:
        tail.clear()
        out["err"].append("landings.jsonl: " + type(e).__name__)
    lands = tail.rows
    out["landing_parents"] = tail.parents.copy()
    recent_cut = now - 2 * 86400
    by_sha = {x["sha"]: x for x in lands}
    out["culprit_landed"] = {}      # culprit commit (8) -> its landing time, for the bisect-and-revert loop
    out["culprit_parent"] = {}      # culprit commit (8) -> main before its landing (the landing is parent..culprit)
    for red in out.get("reds") or []:
        shas = re.findall(r"SHA ([0-9a-f]{7,40})", red.get("summary") or "") + [x["culprit"] for x in red.get("reverts") or [] if x.get("culprit")]
        for c in shas[:1]:
            hit = next((x for x in lands if x["sha"].startswith(c[:12]) or c.startswith(x["sha"])), None)
            if hit:
                out["culprit_landed"][c[:8]] = hit["time"]
                if hit.get("parent"):
                    out["culprit_parent"][c[:8]] = hit["parent"]
    # batches of the last 2 days that list their window ("rows" = landing commits), newest first
    recent = sorted(((ts(b.get("time")) or 0, n, b) for n, b in batches.items() if b.get("rows")), reverse=True)
    recent = [x for x in recent if x[0] > recent_cut][:300]
    holder = {}
    finished_holder = {}
    finished = {"green", "red", "flaky", "infra", "inherited"}
    for t, n, b in reversed(recent):          # newest batch wins
        for sha in b.get("rows") or []:
            row = (n, b.get("observation"), b.get("lane"), t)
            holder[sha[:12]] = row
            if b.get("observation") in finished:
                finished_holder[sha[:12]] = row
    running = []
    for t, n, b in recent:
        if b.get("observation") == "running" and not b.get("stale") and safe_name(n) and t > now - 6 * 3600:
            running.append({"name": n, "sha": (b.get("sha") or "")[:12], "lane": b.get("lane"), "time": t,
                            "rows": [dict(sha=x[:12], job=(by_sha.get(x[:12]) or {}).get("job")) for x in b.get("rows") or []]})
    heads = {}
    for t, n, b in recent:                     # GitHub full-suite head -> the batch that tests it
        if b.get("sha") and b["sha"][:12] not in heads:
            heads[b["sha"][:12]] = {"name": n, "lane": b.get("lane"), "observation": b.get("observation"),
                                    "rows": [dict(sha=x[:12], job=(by_sha.get(x[:12]) or {}).get("job")) for x in b.get("rows") or []]}
    last = [dict(landing) for landing in lands[-20:]]
    for x in last:
        h = finished_holder.get(x["sha"]) or holder.get(x["sha"])
        o = x.pop("obs", None)
        if o:      # the landing row names its batch itself (newer rows): it wins over the batch rows scan
            # the batch's own verdict in batch-state.json (e.g. "inherited": the reds were already at its base)
            # wins over the status the landing row copied when the batch ended
            bo_ = (batches.get(o["batch"]) or {}).get("observation") if isinstance(batches.get(o["batch"]), dict) else None
            own = (o["batch"], bo_ or o.get("status"), None, o.get("time"))
            if not h or h[1] not in finished:
                h = own
        x["batch"], x["batch_verdict"] = (h[0], h[1]) if h else (None, x.get("batch_observation"))
        x["batch_at"] = h[3] if h and h[1] not in (None, "running") else None   # verdict time
    today = config.local_time(now).date()
    today_lands = [x for x in lands if x["time"] and config.local_time(x["time"]).date() == today]
    out["landings"] = {"today": len(today_lands),
                       "last_24h": sum(1 for x in lands if x["time"] and now - 86400 < x["time"] <= now),
                       "last": last[::-1], "running": running, "heads": heads, "n_read": len(lands),
                       "elapsed_today": [x["elapsed"] for x in today_lands if x.get("elapsed")],
                       "times": [x["time"] for x in lands if x["time"] and x["time"] > now - 6 * 3600],
                       # landings of the last 36 h (time, commit, the land tool's own verdict) for the green column
                       "recent": [[x["time"], x["sha"], x.get("verdict")] for x in lands if x["time"] and x["time"] > now - 36 * 3600],
                       # the land call of each landing of the last 48 h (landed time - elapsed): the Merge list's time in Landing
                       "calls": {x["sha"]: x["time"] - x["elapsed"] for x in lands if x["time"] and x["elapsed"] and x["time"] > now - 48 * 3600},
                       "browser_progress": browser_progress(running)}
    out["landings"]["returns"] = returns(now)
    try:
        with open(os.path.join(LAND, "turns.json"), encoding="utf-8") as f:
            q = json.load(f).get("queue") or []
        out["landings"]["queue"] = [{"job": str(x.get("job") or x.get("id") or "?")[:60],
                                     "time": x.get("joined_at") or ts(x.get("joined") or x.get("time")) or x.get("time")}
                                    if isinstance(x, dict) else {"job": str(x)[:60], "time": None} for x in q]
    except (OSError, ValueError) as e:
        out["landings"]["queue"] = None
        out["err"].append("turns.json: " + type(e).__name__)


def merge_summary(data, now, hhmm):
    if not data or any(err.startswith("landings.jsonl:") for err in data.get("err", [])):
        return None
    rows = data.get("landings")
    if rows is None:
        return None
    last = max((row for row in rows["last"] if row.get("time")), key=lambda row: row["time"], default={})
    return {"last_1h": sum(0 <= now - t < 3600 for t in rows["times"]),
            "last_24h": rows["last_24h"], "last_pr": None, "last_sha": last.get("sha"),
            "last_at": hhmm(last.get("time"))}


class JsonStream:
    """Decode one JSON value at a time from a text file, so memory follows the largest value, not the file."""
    CHUNK = 1 << 18
    SPACE = re.compile(r"[ \t\n\r]*")
    DECODER = json.JSONDecoder()

    def __init__(self, f):
        self.f, self.buf, self.pos = f, "", 0

    def more(self):
        data = self.f.read(max(self.CHUNK, len(self.buf) - self.pos))
        self.buf, self.pos = self.buf[self.pos:] + data, 0
        return bool(data)

    def peek(self):
        while True:
            self.pos = self.SPACE.match(self.buf, self.pos).end()
            if self.pos < len(self.buf) or not self.more():
                return self.buf[self.pos:self.pos + 1]

    def take(self, chars):
        char = self.peek()
        if not char or char not in chars:
            raise ValueError("expected one of %r at %d" % (chars, self.pos))
        self.pos += 1
        return char

    def value(self):
        while True:
            self.peek()
            try:
                value, end = self.DECODER.raw_decode(self.buf, self.pos)
            except ValueError:
                if self.more():
                    continue
                raise
            if end == len(self.buf) and self.more():
                continue
            self.pos = end
            return value


def cadence_groups(stream):
    """cadence-state.json's "cohort", then each item of "queued_cohorts", decoded one at a time."""
    stream.take("{")
    if stream.peek() == "}":
        return
    while True:
        key = stream.value()
        stream.take(":")
        if key == "queued_cohorts" and stream.peek() == "[":
            stream.take("[")
            if stream.peek() == "]":
                stream.take("]")
            else:
                while True:
                    yield stream.value()
                    if stream.take(",]") == "]":
                        break
        else:
            value = stream.value()
            if key == "cohort":
                yield value
        if stream.take(",}") == "}":
            return


def browser_progress(running):
    """Current Web browser batch size, or the cadence rows waiting for one."""
    active = next((b for b in running if b.get("lane") == "core"), None)
    if active is not None:
        return {"state": "running", "landings": len(active.get("rows") or [])}
    rows = {}
    try:
        with open(os.path.join(LAND, "cadence-state.json"), encoding="utf-8") as f:
            for group in cadence_groups(JsonStream(f)):
                rows.update(dict.fromkeys(waiting_shas(group)))
    except (OSError, ValueError):
        return None
    return {"state": "waiting", "landings": len(rows)}


def waiting_shas(group):
    if not isinstance(group, dict):
        return
    completed = set()
    for item in group.get("complete") or []:
        sha = item.get("sha") if isinstance(item, dict) else item
        if isinstance(sha, str) and sha:
            completed.add(sha)
    for item in group.get("rows") or []:
        if not isinstance(item, dict):
            continue
        sha = item.get("sha")
        if isinstance(sha, str) and sha and sha not in completed:
            yield sha


RETURN_WORD = {"gate-failed": "RED", "rebase-conflict": "CONFLICT", "error": "REFUSED"}
REFUSED_WHY = {"gate-failed": "gate red", "rebase-conflict": "conflict", "FastGateBlocked": "gate red",
               "LandingConflict": "conflict", "RuntimeError": "land tool error", "KeyboardInterrupt": "stopped by hand",
               "FileNotFoundError": "land tool error"}
REVERT_JOB = re.compile(r"auto-revert-(.+)")
REVERT_PROOF = re.compile(r"/revert/([0-9a-f]{7,40})/")
LEDGER_REL = T("{web-site}/land/auto-revert-ledger.jsonl")
INVOC_REL = T("{web-site}/land/land-invocations.jsonl")
# ledger rows that end a revert attempt (rule R098)
REVERT_END = ("fixed-forward", "fix-on-top", "escalated", "landed")
ABS_PATH = re.compile(r"(?<![\w.-])/(?:[\w.@+-]+/)+[\w.@+-]*")   # absolute paths never reach the page


def tail_rows(path, size=1024 * 1024):
    try:
        n = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, n - size))
            data = f.read().split(b"\n")[1 if n > size else 0:]
    except OSError:
        return None
    out = []
    for line in data:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def zulu(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%H:%M:%SZ") if t else "?"


def classify_return(r, ledger):
    """One land call that did not push -> {label, word, say, tone, tip} (rule R098).

    An automatic revert (job auto-revert-<batch>) that stands down is not a refusal: the auto-revert ledger row after the
    call tells why. fixed-forward (the land tool's kind): main was already green again -> grey. A revert conflict
    (the old fix-on-top kind, or escalated with "revert conflict") -> amber, a person decides. Revert-only since 19 Nov
    (rule R080/R099): there is no fix on top. Everything else is a real refusal -> red "refused: <reason>"."""
    job, oc, ek = str(r.get("job") or "?"), r.get("outcome"), r.get("error_kind")
    t0, t1 = ts(r.get("started_at")), ts(r.get("finished_at"))
    why = REFUSED_WHY.get(ek) or REFUSED_WHY.get(oc) or str(ek or oc or "unknown")
    m = REVERT_JOB.fullmatch(job)
    if not m:
        word = RETURN_WORD.get(oc, "REFUSED")
        say = "refused: " + why if word == "REFUSED" else word.lower()
        return {"label": job, "word": word, "say": say, "tone": "red",
                "tip": "%s · %s%s · evidence: %s, job %s at %s" % (job, say, " (%s)" % ek if ek and ek not in say else "",
                                                                  INVOC_REL, job, zulu(t1))}
    batch = m.group(1)
    pm = REVERT_PROOF.search(str(r.get("proof") or ""))
    short = (pm.group(1) if pm else "")[:7]
    end = None
    for x in ledger or []:
        tx = ts(x.get("time"))
        if (x.get("batch") == batch and x.get("kind") in REVERT_END and tx and t0 and tx >= t0 and tx <= (t1 or tx) + 1800
                and (not short or str(x.get("culprit") or "").startswith(short))):
            end = x
            break
    short = short or str((end or {}).get("culprit") or "")[:7]
    label = (short + " revert") if short else "revert " + batch[-6:]
    kind, reason = (end or {}).get("kind"), ABS_PATH.sub("…", str((end or {}).get("reason") or ""))
    if kind == "fixed-forward":
        word, say, tone = "STOOD DOWN", "revert stood down: main already green", "grey"
        fb = str(end.get("fixed_by") or "")[:7]
        reason = (reason or "main already green") + (" by " + fb if fb else "")
    elif kind == "fix-on-top" or (kind == "escalated" and "conflict" in reason) or (not end and oc == "rebase-conflict"):
        word, say, tone = "STOOD DOWN", "revert stood down: conflict, a person decides", "amber"
        reason = reason or "the revert does not apply on main"
    elif kind == "escalated" and "gate" in reason or (not end and oc == "gate-failed"):
        word, say, tone = "REFUSED", "refused: gate red", "red"
    else:
        word, say, tone = "REFUSED", "refused: " + (reason[:40] if kind == "escalated" and reason else why), "red"
    ev = ("%s, %s %s" % (LEDGER_REL, kind, zulu(ts(end.get("time"))))) if end else "%s, job %s at %s" % (INVOC_REL, job, zulu(t1))
    tip = "automatic revert of %s (batch %s) · %s%s · evidence: %s" % (
        short or "?", batch, say, " — " + reason[:160] if reason else "", ev)
    return {"label": label, "word": word, "say": say, "tone": tone, "tip": tip}


def return_commit(receipt):
    sha = receipt.get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return {}
    for tree in (receipt.get("worktree"), config.WEB_CHECKOUT):
        if not isinstance(tree, (str, os.PathLike)) or not tree:
            continue
        try:
            result = subprocess.run(["git", "log", "-1", "--no-show-signature", "--format=%B", sha, "--"],
                                    cwd=tree, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, errors="replace", timeout=2)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and result.stdout:
            return {"sha": sha[:12], "title": shape.clean(result.stdout.splitlines()[0]).strip()[:160]}
    return {"sha": sha[:12]}


def returns(now, hours=3):
    """Land calls of the last hours that did not push, newest first: the job goes back to its author with the reason."""
    out = []
    rows = tail_rows(os.path.join(LAND, "land-invocations.jsonl"))
    if rows is None:
        return None
    ledger = None
    for r in reversed(rows):
        t = ts(r.get("finished_at"))
        if not t or t < now - hours * 3600 or r.get("outcome") == "pushed" or not r.get("job"):
            continue
        if ledger is None and REVERT_JOB.fullmatch(str(r["job"])):
            ledger = tail_rows(os.path.join(LAND, "auto-revert-ledger.jsonl")) or []
        c = classify_return(r, ledger)
        out.append({"time": t, "job": str(r["job"])[:60], "word": c["word"], "label": c["label"][:24], "say": c["say"][:60],
                    "tone": c["tone"], "tip": c["tip"][:400],
                    "why": str(r.get("error_kind") or r.get("outcome") or "")[:40], "started": ts(r.get("started_at")),
                    **return_commit(r)})
        if len(out) == 20:
            break
    return out


if __name__ == "__main__":
    if not LAND:
        raise SystemExit("Set the legacy source directory in the project registration.")
    print(json.dumps(read(days=float(sys.argv[1]) if len(sys.argv) > 1 else 7), separators=(",", ":")))
