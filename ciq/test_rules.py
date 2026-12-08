"""The admission rule registry: every CIQ refusal has a registry rule, and every rule
enforces. Run: python3 -m unittest -v test_rules"""
import os as _os
_os.environ.setdefault("COMPUTE_SITE_CONFIG", _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "testdata", "site.json"))
import ast
import json
import os
import random
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ciq
import ciq_rules
from ciq_site import T  # noqa: E402  (real names: the site file's names section)


def fit(**extra):
    return dict({"fit": True, "cpu": 2.0, "cores": 10, "mem": 60}, **extra)


class Base(unittest.TestCase):
    def setUp(self):
        self.log = []
        self.q = ciq.Queue(log=self.log.append)
        self.q.policy["mode"] = "order"
        self.now = 1000000.0

    def job(self, name, lane="work", **extra):
        job, reply = self.q.hello(dict({"id": name, "lane": lane, "submitted_at": self.now}, **extra), self.now)
        self.assertTrue(reply["ok"])
        return job


class PartCap(Base):
    host = T("{mini1}")
    alternate = T("{mini2}")
    group = "suite:"
    part = {"groups": [group], "group": group, "default": 1, "overrides": {}}

    def report(self, job, *hosts):
        return self.q.report(job, {host: fit(cpu_at=self.now) for host in hosts}, self.now)

    def assert_capped(self, reply, count="1/1"):
        denial = reply["deny"].get(self.host, {})
        self.assertEqual(denial.get("rule"), "suite_part_cap", reply)
        self.assertIn(count, denial["why"])
        self.assertNotIn(self.host, reply["turn"])

    def test_running_part_blocks_then_releases_the_host(self):
        first = self.job("first", "batch", part=self.part)
        second = self.job("second", "batch", part=self.part)
        self.assertEqual(self.report(first, self.host)["turn"], [self.host])
        self.assertTrue(self.q.take_turn(first, self.host, self.now))
        self.assert_capped(self.report(second, self.host))
        self.q.gone(first, self.now)
        self.assertEqual(self.report(second, self.host)["turn"], [self.host])

    def test_live_turn_blocks_until_expiration(self):
        first = self.job("first", "batch", part=self.part)
        second = self.job("second", "batch", part=self.part)
        self.assertEqual(self.report(first, self.host)["turn"], [self.host])
        self.assert_capped(self.report(second, self.host))
        self.now += max(self.q.policy["grant_s"], self.q.short_turn_ttl(self.host) or 0) + 1
        self.assertEqual(self.report(second, self.host)["turn"], [self.host])

    def test_running_and_offered_parts_count_together(self):
        part = dict(self.part, overrides={self.host: 2})
        first, second, third = [self.job(name, "batch", part=part) for name in ("first", "second", "third")]
        self.assertEqual(self.report(first, self.host)["turn"], [self.host])
        self.assertTrue(self.q.take_turn(first, self.host, self.now))
        self.assertEqual(self.report(second, self.host)["turn"], [self.host])
        self.assert_capped(self.report(third, self.host), "2/2")

    def test_cross_lane_member_blocks_and_an_alternate_gets_the_offer(self):
        trace = []
        self.q.trace = trace.append
        first = self.job("first", "work", part={"groups": [self.group]})
        second = self.job("second", "batch", part=self.part)
        self.assertTrue(self.q.take(first, self.host, self.now))
        reply = self.report(second, self.host, self.alternate)
        self.assert_capped(reply)
        self.assertEqual(reply["turn"], [self.alternate])
        self.assertIn({self.host: "suite_part_cap"},
                      [row["hosts"] for row in self.log if row["ev"] == "rule_refuse" and row["job"] == second.id])
        self.assertEqual(trace[-1]["facts"]["hosts"][self.host], "part_cap")

    def test_missing_and_null_are_legacy_jobs(self):
        first = self.job("first", "work", part={"groups": [self.group]})
        self.assertTrue(self.q.take(first, self.host, self.now))
        for name, extra in (("missing", {}), ("null", {"part": None})):
            with self.subTest(name=name):
                job = self.job(name, "batch", **extra)
                self.assertEqual(self.report(job, self.host)["turn"], [self.host])
                self.q.gone(job, self.now)


class Registry(Base):
    def test_every_refusal_of_a_pass_names_its_rule(self):
        why = "memory guard: used 87.5% (app + wired + compressor) > 85%"
        job = self.job("one")
        self.q.policy["sampler"] = False
        reply = self.q.report(job, {T("{mini3}"): fit(memory_guard=[["gt", 87.5, 85, why]]),
                                    T("{mini1}"): fit(cpu=10, cpu_at=self.now),
                                    T("{mini2}"): {"fit": False, "why": "disk", "msg": "disk internal 19-0-0.5=18<20GB"}},
                              self.now, cpu_gate=True)
        self.assertEqual(reply["deny"][T("{mini3}")]["rule"], "mem_used")
        self.assertEqual(reply["deny"][T("{mini1}")]["rule"], "cpu_busy")
        record = [row for row in self.log if row["ev"] == "rule_refuse"][-1]
        self.assertEqual(record["hosts"], {T("{mini3}"): "mem_used", T("{mini1}"): "cpu_busy", T("{mini2}"): "disk_floor"})

    def test_a_legacy_shadow_mode_does_not_disable_the_memory_guard(self):
        why = "memory guard: used 87.5% (app + wired + compressor) > 85%"
        self.q.policy["rules"] = {"mem_used": {"mode": "shadow", "_note": "test"}}
        job = self.job("one")
        report = {T("{mini3}"): fit(memory_guard=[["gt", 87.5, 85, why]])}
        reply = self.q.report(job, report, self.now)
        self.assertEqual(reply["turn"], [])
        self.assertEqual(reply["deny"][T("{mini3}")]["rule"], "mem_used")
        self.assertFalse(any(row["ev"] == "rule_shadow" for row in self.log))

    def test_registry_rules_have_every_field(self):
        self.assertEqual(ciq_rules.validate(), [])
        broken = [dict(ciq_rules.RULES[0], harm="")]
        self.assertIn((broken[0]["id"], "missing harm"), ciq_rules.validate(broken))

    def test_ciq_builds_no_refusal_outside_refuse(self):
        """Source check: a dict literal with the keys kind and why is a refusal; only ciq_rules.refuse builds one."""
        tree = ast.parse(open(os.path.join(HERE, "ciq.py")).read())
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = {key.value for key in node.keys if isinstance(key, ast.Constant)}
                if {"kind", "why"} <= keys:
                    found.append(node.lineno)
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "dict":
                names = {kw.arg for kw in node.keywords}
                if "why" in names and node.args and getattr(node.args[0], "id", "") == "denial":
                    found.append(node.lineno)
        self.assertEqual(found, [], "refusals built outside Queue.refuse at ciq.py lines %s" % found)

    def test_texts_classify(self):
        cases = {
            "disk gate (CIQ): 31.94 free - 0.50 need < 32.00 GiB": ("disk_floor", False),
            "disk internal 19-0-0.5=18<20GB": ("disk_floor", False),
            "disk gate (CIQ): 84.91 - 70.00 reserved - 5.00 need < 12.00 GiB": (None, None),     # deleted disk_reservation
            "memory guard: used 86.0% (app + wired + compressor) > 85%": ("mem_used", True),
            "memory guard: used 95.0% (app + wired + compressor) > 85%": ("mem_used", False),
            "memory guard: swap-outs 99022 pages/min > 3000": ("mem_pressure", False),
            "CPU placement: 0.00 free, 2.00 needed, 10.00 busy, 0.00 warmup": ("cpu_busy", False),
            "20260101021950-17d0 (work, due 394s earlier) goes first": ("queue_order", True),
            "host probe unavailable": ("probe_missing", None),
            "home probe unavailable": ("probe_missing", None),
            "tool missing: go": ("incompatible", False),
            "host-a: tool missing: node@22,git-lfs": ("incompatible", False),
            "host-a: requirement java,go not offered": ("incompatible", False),
            T("{linux1}: platform linux, job wants --os darwin"): ("incompatible", False),
            "platform linux, job wants --os darwin": ("incompatible", False),
            T("suite gate: part cap {mini1} /x/{web}:* 1/1"): ("suite_part_cap", None),
            "tool_java: exit 1": ("incompatible", False),
            "host-a: no docker or services jobs": ("incompatible", False),
            "host-a: headed-session capability not offered": ("incompatible", False),
            "host-a cannot run this job": ("incompatible", False),
            "host-a is in never_use_hosts": ("incompatible", False),
            T("{linux1}: command matches deny /Applications/"): ("incompatible", False),
        }
        for text, want in cases.items():
            self.assertEqual(ciq_rules.text_room(text), want, text)
        for text in ("a text no rule makes", "workshop: exit 1", "docker container still starting",
                     "runner role assignment pending", "platform: probe did not return"):
            self.assertNotEqual(ciq_rules.classify(text)[0], "incompatible", text)

    def test_replay_counts_job_seconds_by_rule(self):
        rows = [
            {"t": 0, "ev": "wait", "job": "a", "why": T("{mini3}: memory guard: used 86.0% (app + wired + compressor) > 85%; "
                                                    "{mini1}: CPU placement: 0.00 free, 2.00 needed, 10.00 busy, 0.00 warmup")},
            {"t": 100, "ev": "wait", "job": "a", "why": T("{mini3}: something new")},
            {"t": 160, "ev": "start", "job": "a"},
        ]
        result = ciq_rules.replay(rows)
        self.assertEqual(result["rules"]["mem_used"]["with_room_s"], 100)
        self.assertEqual(result["rules"]["cpu_busy"]["job_s"], 100)
        self.assertEqual(result["rules"]["cpu_busy"]["with_room_s"], 0)
        self.assertEqual(result["with_room_s"], 100)
        self.assertEqual(result["unknown"], {"something new": 60})


class Meter(Base):
    def disk(self, free, need=5.0, floor=12.0):
        return {"free_gib": free, "floor_gib": floor, "need_gib": need, "default_gib": 5.0, "measured_at": self.now}

    def test_a_guard_refusal_under_the_capacity_line_counts_with_room(self):
        """heavy's 85 % memory guard refuses at 86 % used: under the 92 % capacity line the host has room."""
        why = "memory guard: used 86.0% (app + wired + compressor) > 85%"
        job = self.job("waiting")
        report = {T("{mini1}"): fit(cpu=2.0, cpu_at=self.now, memory_guard=[["gt", 86.0, 85, why]])}
        reply = self.q.report(job, report, self.now)
        self.assertEqual(reply["deny"][T("{mini1}")]["rule"], "mem_used")
        self.assertNotIn(T("{mini1}"), self.q.room_hosts(job))              # the old meter: no room
        self.assertTrue(self.q.measured_room(job, T("{mini1}"), "mem_used", reply["deny"][T("{mini1}")]))
        self.q.report(job, report, self.now + 20)
        rules = self.q.rules_status(self.now + 20)
        self.assertEqual(rules["by_rule"]["mem_used"]["with_room_s"], 20)
        self.assertEqual(rules["with_room_s"], 20)
        record = [row for row in self.log if row["ev"] == "rule_refuse"][-1]
        self.assertEqual(record["with_room"], [T("{mini1}")])

    def test_a_capacity_refusal_has_no_room(self):
        self.q.policy["sampler"] = False
        job = self.job("waiting")
        report = {T("{mini1}"): fit(cpu=10, cpu_at=self.now), T("{mini3}"): fit(cpu=2, cpu_at=self.now, disk_inputs=self.disk(14.0))}
        self.q.report(job, report, self.now, cpu_gate=True)
        report = {T("{mini1}"): fit(cpu=10, cpu_at=self.now + 10), T("{mini3}"): fit(cpu=2, cpu_at=self.now + 10, disk_inputs=self.disk(14.0))}
        self.q.report(job, report, self.now + 10, cpu_gate=True)
        rules = self.q.rules_status(self.now + 10)
        self.assertEqual(rules["by_rule"]["cpu_busy"], dict(rules["by_rule"]["cpu_busy"], job_s=10, with_room_s=0))
        self.assertEqual(rules["by_rule"]["disk_floor"]["with_room_s"], 0)
        self.assertEqual(rules["with_room_s"], 0)

    def test_the_85_percent_guard_has_room_under_the_capacity_line(self):
        job = self.job("waiting")
        report = {T("{mini3}"): {"fit": False, "why": "mem", "msg": "memory guard: used 86.0% (app + wired + compressor) > 85%"},
                  T("{mini1}"): {"fit": False, "why": "mem", "msg": "memory guard: used 96.0% (app + wired + compressor) > 85%"}}
        self.assertTrue(self.q.measured_room(job, T("{mini3}"), "mem_used") is False)   # no report yet
        self.q.report(job, report, self.now)
        self.assertTrue(self.q.measured_room(job, T("{mini3}"), "mem_used"))
        self.assertFalse(self.q.measured_room(job, T("{mini1}"), "mem_used"))

    def test_a_job_with_a_turn_books_no_room(self):
        job = self.job("waiting")
        self.q.report(job, {T("{mini1}"): fit(cpu_at=self.now), T("{mini3}"): fit(cpu=10, cpu_at=self.now)}, self.now)
        self.q.report(job, {T("{mini1}"): fit(cpu_at=self.now)}, self.now + 10)
        self.assertEqual(self.q.rules_status(self.now + 10)["with_room_s"], 0)


class Relaxations(Base):
    """STRICT-RULES-ROOT step 5: the relaxations of the rules."""

    def disk(self, free, need=2.0, floor=30.0, at=None):
        return {"free_gib": free, "floor_gib": floor, "need_gib": need, "default_gib": 2.0,
                "measured_at": self.now if at is None else at}

    def run_on(self, host, name, at):
        other = self.job(name)
        self.q.report(other, {host: fit(cpu_at=at, disk_inputs=self.disk(200.0, need=5.0, at=at))}, at)
        self.q.take(other, host, at)
        return other

    def test_an_earlier_job_blocks_only_while_the_host_cannot_start_both(self):
        earlier = self.job("earlier", lane="gate", cpu=2.0)
        later = self.job("later", lane="batch", cpu=2.0)
        self.q.report(earlier, {T("{mini1}"): fit(cpu=2.0)}, self.now)
        self.assertEqual(self.q.report(later, {T("{mini1}"): fit(cpu=2.0)}, self.now + 1)["deny"][T("{mini1}")]["rule"],
                         "one_turn")          # the earlier job's live turn holds the host whatever the room
        later_at = self.now + 31              # grant_s 30: the earlier job waits without a turn
        self.assertEqual(self.q.report(later, {T("{mini1}"): fit(cpu=2.0)}, later_at + 1)["turn"], [T("{mini1}")])
        self.q.lost(later, T("{mini1}"), "test", later_at + 2)
        tight = fit(cpu=7.0)                 # 3 idle cores: not room for 2 + 2
        self.assertEqual(self.q.report(later, {T("{mini1}"): tight}, later_at + 3)["deny"][T("{mini1}")]["rule"], "queue_order")

    def test_turn_seconds_name_their_host(self):
        job = self.job("one")
        self.q.report(job, {T("{laptop}"): fit(cpu_at=self.now)}, self.now)
        self.q.report(job, {T("{laptop}"): fit(cpu_at=self.now + 20)}, self.now + 20)
        minute = int((self.now + 20) // 60)
        self.assertEqual(self.q.room[minute].get(T("turnhost|work|{laptop}")), 20.0)
        self.assertEqual(self.q.room[minute].get("cause|work|turn"), 20.0)


class OneTurnAlways(Base):
    """SIMPLER.md section 4 PR 6: no setting or meter can stop the one-turn rule. Once the demoter
    shadowed queue_order and one turn per host went with it (no turn refusal for two hours)."""

    HOST = T("{mini3}")
    MODE_VALUES = ("enforce", "shadow", "act", "log", "off", None)

    def settings(self):
        for value in self.MODE_VALUES:
            for rule_id in ("queue_order", "one_turn"):
                yield rule_id, lambda q, r=rule_id, v=value: q.policy.setdefault("rules", {}).update({r: {"mode": v}})
        yield "old one_per_host", lambda q: q.policy["turns"].update(one_per_host=False)

    def second_waits(self, change, measured, order_shadow):
        self.setUp()
        change(self.q)
        if order_shadow:
            self.q.policy.setdefault("rules", {}).setdefault("queue_order", {"_note": "t"})["mode"] = "shadow"
        report = (lambda: {self.HOST: fit(cpu=0, cpu_at=self.now)}) if measured else (lambda: {self.HOST: fit(cpu=0)})
        first, second = self.job("first"), self.job("second")
        self.assertEqual(self.q.report(first, report(), self.now, cpu_gate=measured)["turn"], [self.HOST])
        reply = self.q.report(second, report(), self.now + 1, cpu_gate=measured)
        self.assertEqual(reply["turn"], [])
        self.assertEqual(reply["deny"][self.HOST]["job"], "first")
        self.assertFalse(self.q.take_turn(second, self.HOST, self.now + 1))
        self.assertTrue(self.q.take_turn(first, self.HOST, self.now + 2))
        self.assertEqual(self.q.report(second, report(), self.now + 3, cpu_gate=measured)["turn"], [self.HOST])

    def test_no_setting_or_meter_stops_the_one_turn_rule(self):
        for name, change in self.settings():
            for measured in (False, True):
                for order_shadow in (False, True):     # with queue_order in shadow lane order hides nothing
                    with self.subTest(setting=name, measured=measured, order_shadow=order_shadow):
                        self.second_waits(change, measured, order_shadow)

    def test_the_one_turn_texts_classify(self):
        self.assertEqual(ciq_rules.classify("turn on mini3 given to first 1s ago")[0], "one_turn")
        self.assertEqual(ciq_rules.classify("previous turn not taken; host cooling down")[0], "one_turn")



class RouterGuards(Base):
    """STRICT-RULES-ROOT step 7: heavy sends its part cap refusal as a router guard; CIQ enforces it."""

    PART = {"why": "class", "msg": T("suite gate: part cap {mini1} {app}-batch-* 3/3")}

    def test_an_enforced_router_guard_refuses_as_before(self):
        job = self.job("one")
        reply = self.q.report(job, {T("{mini1}"): fit(cpu_at=self.now, router_guards=[self.PART])}, self.now)
        self.assertEqual(reply["turn"], [])
        self.assertIs(reply["router_guards"], True)
        self.assertEqual(job.hosts[T("{mini1}")], dict(job.hosts[T("{mini1}")], fit=False, why="class", msg=self.PART["msg"]))
        self.assertNotIn("router_guards", job.hosts[T("{mini1}")])
        record = [row for row in self.log if row["ev"] == "rule_refuse"][-1]
        self.assertEqual(record["hosts"], {T("{mini1}"): "suite_part_cap"})

    def test_the_same_pass_as_heavys_old_refusal(self):
        old, new = self.job("old"), self.job("new")
        before = self.q.report(old, {T("{mini1}"): {"fit": False, "why": "class", "msg": self.PART["msg"], "cpu": 2.0, "cores": 10,
                                              "mem": 60}}, self.now)
        after = self.q.report(new, {T("{mini1}"): fit(router_guards=[self.PART])}, self.now)
        self.assertEqual((before["turn"], before["deny"]), (after["turn"], after["deny"]))

    def test_legacy_shadow_setting_cannot_disable_the_part_cap(self):
        self.q.policy["rules"] = {"suite_part_cap": {"mode": "shadow"}}
        job = self.job("one")
        reply = self.q.report(job, {T("{mini1}"): fit(cpu_at=self.now, router_guards=[self.PART])}, self.now)
        self.assertEqual(reply["turn"], [])
        self.assertEqual(job.hosts[T("{mini1}")]["msg"], self.PART["msg"])

    def test_the_client_sends_the_router_guards(self):
        import ciq_client
        self.assertIn("router_guards", ciq_client.REPORT_KEYS)
        self.assertEqual(ciq_client.cpu_report({"cpu_at": 1, "router_guards": [self.PART]})["router_guards"], [self.PART])


# ---- smoothed cpu_busy line ----------------------------------------------------------------


class AuditCore(Base):
    """CIQ audit Domain 1, core part: C7, C8, C12, C15, C16 and the report half of C17."""
    hosts = (T("{mini1}"), T("{mini2}"))
    part = {"groups": ["suite:"], "group": "suite:", "default": 1, "overrides": {}}

    def batch(self, name, project, batch=None, **extra):
        return self.job(name, "batch", merge_batch={"project": project, "id": batch or name}, **extra)

    def report(self, job, fits=True, **options):
        row = fit(cpu_at=self.now) if fits else {"fit": False, "why": "cpu", "cpu": 9.0, "cores": 10}
        return self.q.report(job, {host: dict(row) for host in self.hosts}, self.now, cpu_gate=True, **options)

    def start(self, job):
        self.assertTrue(self.q.take_turn(job, self.report(job)["turn"][0], self.now))

    def hand_over(self, holder, rival, victim):
        """The audit's adversarial order (cx06, cx14): the rival's pass comes first after the holder's end."""
        self.q.gone(holder, self.now)
        first = self.report(rival)
        return first, self.report(victim)

    def test_a_late_batch_that_was_held_takes_the_turn_before_a_younger_batch(self):
        for name, projects in (("C7 three projects", ("alpha", "beta", "gamma")), ("C8 unit and core", ("p", "p", "p"))):
            with self.subTest(name):
                self.setUp()
                late = self.q.policy["lanes"]["batch"]
                holder = self.batch("holder", projects[0])
                self.start(holder)
                victim = self.batch("victim", projects[1])
                waits = []
                for lap in range(1, 6):
                    self.now += 590
                    self.assertIn("merge_batch_hold", self.report(victim))
                    rival = self.batch("rival-%d" % lap, projects[2])
                    self.report(rival)
                    self.now += 10
                    first, second = self.hand_over(holder, rival, victim)
                    if second["turn"]:
                        self.assertIn("merge_batch_hold", first)
                        break
                    waits.append(self.now - victim.submitted)
                    self.assertTrue(self.q.take_turn(rival, first["turn"][0], self.now))
                    holder = rival
                self.assertTrue(second["turn"], "no turn after %s s" % waits)
                self.assertTrue(all(wait <= late for wait in waits), waits)
                self.assertLessEqual(self.now - victim.submitted, late + 600)

    def test_a_late_batch_that_finds_no_mac_does_not_hold_the_turn(self):
        holder, victim, rival = self.batch("holder", "alpha"), self.batch("victim", "beta"), self.batch("rival", "gamma")
        self.start(holder)
        self.now += 2000
        self.report(victim)
        first, second = self.hand_over(holder, rival, victim)
        self.assertIn("merge_batch_hold", first)
        self.assertEqual(self.report(victim, fits=False)["turn"], [])
        self.assertEqual(len(self.report(rival)["turn"]), 1)

    def test_a_late_batch_that_stops_passing_blocks_no_longer_than_its_report_is_fresh(self):
        holder, victim, rival = self.batch("holder", "alpha"), self.batch("victim", "beta"), self.batch("rival", "gamma")
        self.start(holder)
        self.now += 2000
        self.report(victim)
        self.q.gone(holder, self.now)
        self.assertIn("merge_batch_hold", self.report(rival))
        self.now += 2 * self.q.policy["fresh_s"] + 1
        self.q.expire(self.now)
        self.assertEqual(len(self.report(rival)["turn"]), 1)

    def test_a_batch_that_is_not_late_has_no_priority(self):
        holder, victim, rival = self.batch("holder", "alpha"), self.batch("victim", "beta"), self.batch("rival", "gamma")
        self.start(holder)
        self.now += self.q.policy["lanes"]["batch"] - 1
        self.report(victim)
        first, second = self.hand_over(holder, rival, victim)
        self.assertEqual(len(first["turn"]), 1)

    def test_a_plain_take_over_the_part_cap_is_recorded_and_logged_as_a_break(self):
        host = self.hosts[0]
        first, second, third, fourth = (self.job("part-%d" % i, "gate", part=self.part) for i in range(4))
        self.assertTrue(self.q.take(first, host, self.now))
        self.assertEqual(self.q.counts["order_breaks"], 0)
        self.assertTrue(self.q.take(second, host, self.now))
        self.assertEqual((second.state, second.host, self.q.counts["order_breaks"]), ("running", host, 1))
        rows = [row for row in self.log if row["ev"] == "order_break"]
        self.assertEqual([(row["job"], row["rule"]) for row in rows], [(second.id, "suite_part_cap")])
        self.assertIn("2/1", self.q.report(third, {host: fit(cpu_at=self.now)}, self.now)["deny"][host]["why"])

    def test_a_turn_is_not_taken_when_a_plain_take_filled_the_part_cap(self):
        host = self.hosts[0]
        first, second = (self.job("part-%d" % i, "gate", part=self.part) for i in range(2))
        self.assertEqual(self.q.report(first, {host: fit(cpu_at=self.now)}, self.now)["turn"], [host])
        self.assertTrue(self.q.take(second, host, self.now))
        self.assertFalse(self.q.take_turn(first, host, self.now))
        self.assertEqual(first.state, "waiting")

    def test_a_part_cap_of_zero_is_no_cap_as_in_heavy(self):
        host = self.hosts[0]
        for name, part in (("default", dict(self.part, default=0)), ("override", dict(self.part, overrides={host: 0}))):
            with self.subTest(name):
                self.setUp()
                first, second = (self.job("part-%d" % i, "gate", part=part) for i in range(2))
                self.assertTrue(self.q.take(first, host, self.now))
                self.assertIsNone(self.q.part_cap_refusal(second, host, self.now))
                self.assertTrue(self.q.take(second, host, self.now))
                self.assertEqual(self.q.counts["order_breaks"], 0)

    def test_the_offer_of_a_batch_leaves_with_its_last_job(self):
        for index in range(20):
            job = self.batch("offer-%d" % index, "project-%d" % index, take_refusal=True)
            peer = self.batch("peer-%d" % index, "project-%d" % index, "offer-%d" % index, take_refusal=True)
            self.q.report(job, {}, self.now, cpu_gate=True, merge_batch_local=True)
            self.assertEqual(list(self.q.offers), [job.batch_key])
            self.now += self.q.policy["grant_s"] + 1
            self.q.expire(self.now)
            self.q.gone(job, self.now)
            self.q.expire(self.now)
            self.assertEqual(list(self.q.offers), [job.batch_key])
            self.q.gone(peer, self.now)
            self.q.expire(self.now)
            self.assertEqual(self.q.offers, {})

    def test_an_offer_younger_than_the_grant_time_outlives_its_batch(self):
        job = self.batch("offer", "alpha", take_refusal=True)
        self.q.report(job, {}, self.now, cpu_gate=True, merge_batch_local=True)
        self.q.gone(job, self.now + 20)
        self.q.expire(self.now + 20)
        self.assertEqual(self.q.offers, {job.batch_key: self.now})
        self.q.expire(self.now + self.q.policy["grant_s"] + 1)
        self.assertEqual(self.q.offers, {})

    def test_a_second_take_of_a_running_job_is_not_a_second_start(self):
        host, other = self.hosts
        job = self.job("once", "gate")
        self.assertTrue(self.q.take(job, host, self.now))
        self.assertTrue(self.q.take(job, host, self.now + 1))
        self.assertFalse(self.q.take(job, other, self.now + 2))
        self.assertEqual((job.host, job.started, self.q.counts["started"]), (host, self.now, 1))
        self.assertEqual([row["ev"] for row in self.log if row["ev"] == "start"], ["start"])
        self.assertEqual(sum(self.q.scheduler_hour(self.now).starts.values()), 1)

    def test_a_host_row_with_a_bad_number_is_dropped_and_the_pass_answers(self):
        host, other = self.hosts
        job = self.job("rows")
        for key, value in (("cores", "10"), ("cpu", "lots"), ("mem", [60]), ("cpu_at", {}), ("cores", float("nan")),
                           ("cpu", float("inf")), ("cpu", -1), ("cores", True)):
            for row in (fit(cpu_at=self.now), {"fit": False, "why": "policy", "cpu": 1.0, "cores": 10}):
                with self.subTest(key=key, value=value, fit=row["fit"]):
                    reply = self.q.report(job, {host: dict(row, **{key: value}), other: fit(cpu_at=self.now)}, self.now,
                                          cpu_gate=True)
                    self.assertEqual((reply["turn"], reply["deny"]), ([other], {}))
                    self.assertNotIn(host, job.hosts)
                    json.dumps(self.q.status(self.now), allow_nan=False)

    def test_no_host_row_makes_a_pass_or_the_status_raise(self):
        keys = ("fit", "why", "msg", "cpu", "cores", "mem", "cpu_at", "cpu_grants", "cpu_jobs", "disk_inputs", "load",
                "load_sample", "placement_cpu", "completed", "memory_guard", "disk_guard")
        values = ("10", "lots", [], {}, None, True, False, -1, float("nan"), float("inf"), [1], {"a": 1}, 5, 0, 2.5, "policy",
                  "cpu", [[]], {"free_gb": "x"}, 1e6)
        rng = random.Random(13132)
        jobs = [self.job("fuzz-%d" % i, lane, whole=lane == "hotfix") for i, lane in enumerate(("work", "gate", "hotfix"))]
        jobs.append(self.job("fuzz-batch", "batch", merge_batch={"project": "p", "id": "b"}))
        for step in range(400):
            hosts = {}
            for host in self.hosts + (ciq.AGENT_HOME_HOST,):
                row = fit(cpu_at=self.now) if rng.random() < 0.7 else {"fit": False, "why": "policy", "cpu": 1.0, "cores": 10}
                for _ in range(rng.randint(1, 3)):
                    row[rng.choice(keys)] = rng.choice(values)
                hosts[host] = row if rng.random() < 0.95 else rng.choice(values)
            self.q.policy["sampler"] = rng.random() < 0.3
            job = rng.choice(jobs)
            try:
                reply = self.q.report(job, hosts, self.now, cpu_gate=rng.random() < 0.8)
                json.dumps(reply, allow_nan=False)
                json.dumps(self.q.status(self.now), allow_nan=False)
                self.q.expire(self.now)
            except Exception as error:
                self.fail("step %d: %r for %r" % (step, error, hosts))
            if job.state != "waiting":
                self.q.requeue(job, self.now, "fuzz")
            self.now += rng.choice((1, 20, 50))


class Overload460Base(unittest.TestCase):
    def setUp(self):
        self.log = []
        self.q = ciq.Queue(log=self.log.append)
        self.q.policy["mode"] = "order"
        self.now = 1000000.0

    def job(self, name, lane="batch", **extra):
        job, _ = self.q.hello(dict({"id": name, "lane": lane, "submitted_at": self.now}, **extra), self.now)
        return job

    def sample(self, host, t, busy, load1=5.0, cores=10):
        self.q.samples[host] = (t, {"t": t, "cores": cores, "cpu_busy": busy, "load1": load1})


class SampleHistory(Overload460Base):
    def test_the_sample_store_keeps_busy_history_and_drops_it_with_the_host(self):
        self.sample(T("{mini2}"), self.now - 2, 9.0)
        self.sample(T("{mini2}"), self.now - 2, 9.5)                # the same sample time again: not a new reading
        self.sample(T("{mini2}"), self.now, 10.0)
        readings = lambda since: [(row.at, row.busy) for row in self.q.samples.placement_readings(T("{mini2}"), since)]
        self.assertEqual(readings(self.now - 30), [(self.now - 2, 9.0), (self.now, 10.0)])
        self.q.samples.pop(T("{mini2}"), None)
        self.assertEqual(readings(0), [])


class SlowSampledHost(Overload460Base):
    def test_a_mini_with_its_own_period_keeps_its_sample_for_two_periods(self):
        self.q.policy["sampler_limits"] = {T("{mini1}"): {"every_s": 15, "max_self_pct": 2.0}}
        self.sample(T("{mini1}"), self.now - 20, 10.0, load1=55.0)
        self.sample(T("{mini2}"), self.now - 20, 10.0, load1=55.0)
        self.assertEqual(self.q.sample(T("{mini1}"), self.now)["load1"], 55.0)
        self.assertIsNone(self.q.sample(T("{mini2}"), self.now))
        self.assertEqual(self.q.measured_load(T("{mini1}"), fit(cpu=10.0, load=[10.0]), self.now)[2], "sample")
        self.assertIsNone(self.q.sample(T("{mini1}"), self.now + 15))      # 35 s > 2 x 15 s


# ---- seeded random walks over the real Queue -----------------------------------------------------------
# Seeded random walks over the real Queue. Each walk drives four
# clients of two merge batches through hello (with repeated ids), measured and unmeasured passes with and without a
# fit, takes, lost turns, clock ticks and disconnects, and checks after every step:
#
# - one merge batch runs at a time (MX-RUN), and the batch view has at most one holder (MX-VIEW);
# - at most one batch has a running job, an untaken grant or a live turn (MX-PERMIT);
# - a connected client's job is the one in the queue under its id (ID-UNIQ);
# - the 5 s state save of the tick ran within the last 5 s of the clock, also after the clock steps back (SAVED);
# - status answers, with finite numbers only (TOTAL-STATUS).
#
# The walks are deterministic (fixed seeds) and take about three seconds.

HOSTS = (T("{mini1}"), T("{mini2}"))
CLIENTS = (("x", "alpha"), ("x", "alpha"), ("x", "alpha"), ("y", "beta"))
TICKS = (1.0, 31.0, 95.0, 100.0, -3600.0)     # the last one: an NTP step back
WALKS, STEPS = 300, 60
PART = {"groups": ["walk:"], "group": "walk:", "default": 1, "overrides": {HOSTS[1]: 2}}


def host_report(now, kind):
    if kind == "fit":
        return {"fit": True, "cpu": 0.0, "cores": 10, "mem": 60, "cpu_at": now}
    if kind == "unmeasured":
        return {"fit": True, "cpu": 2.0, "cores": 10, "mem": 60}
    return {"fit": False, "why": "cpu", "msg": "CPU 9.0 + 3.0 > 10", "cpu": 9.0, "cores": 10, "mem": 60, "cpu_at": now}


class Walk:
    def __init__(self, seed, state):
        self.state = state
        self.rng = random.Random(seed)
        self.q = ciq.Queue()
        self.q.policy["mode"] = "order"
        self.q.policy["lanes"]["batch"] = 60     # a batch is late after 60 s, so the walk meets the late-batch turn
        self.now = 100000.0                      # int(now * 1000) % 100000 == 0: renamed ids repeat every 100 s
        self.starts, self.jumped = 0, False
        self.held = [None] * len(CLIENTS)        # when each client's last pass waited for another batch's turn
        self.jobs = [None] * len(CLIENTS)
        self.turns = [[] for _ in CLIENTS]       # the hosts of each client's last pass reply
        self.trace = []

    def enabled(self):
        ops = [("tick", None, dt) for dt in TICKS]
        for i, job in enumerate(self.jobs):
            if job is None:
                ops.append(("hello", i, None))
                continue
            ops += [("gone", i, None)] + [("pass", i, kind) for kind in ("fit", "nofit", "unmeasured", "local")]
            ops += [(kind, i, host) for host in self.turns[i] for kind in ("take_turn", "take", "lost")]
        return ops

    def step(self):
        kind, i, arg = op = self.rng.choice(self.enabled())
        q, now, job = self.q, self.now, self.jobs[i] if i is not None else None
        if kind == "tick":
            self.now += arg
            q.expire(self.now)
        elif kind == "hello":
            name, project = CLIENTS[i]
            self.jobs[i] = q.hello({"id": name, "lane": "batch", "cpu": 1, "submitted_at": now, "part": PART,
                                    "take_refusal": i % 2 == 1, "merge_batch": {"project": project, "id": "b1"}}, now)[0]
            op += (self.jobs[i].id,)
        elif kind == "pass":
            idle = not any(j.state != "waiting" or j.batch_grant or j.turn for j in q.jobs.values())
            late = [(j.submitted, j.batch_key) for j, held in zip(self.jobs, self.held)
                    if held is not None and now > j.due and 0 <= now - held <= 2 * q.policy["fresh_s"]]
            reply = q.report(job, {h: host_report(now, arg) for h in HOSTS}, now, cpu_gate=True,
                             merge_batch_local=arg == "local")
            self.turns[i] = list(reply["turn"])
            self.held[i] = now if "merge_batch_hold" in reply else None
            self.jumped = bool(idle and late and min(late)[1] != job.batch_key and reply["turn"])
            op += (self.turns[i],)
        elif kind in ("take_turn", "take"):
            waiting = job.state == "waiting"
            op += ((q.take_turn if kind == "take_turn" else q.take)(job, arg, now),)
            self.starts += waiting and op[-1]
        elif kind == "lost":
            q.lost(job, arg, "lock refused", now)
            self.turns[i].remove(arg)
        else:
            q.gone(job, now)
            self.jobs[i], self.turns[i], self.held[i] = None, [], None
        self.trace.append("t+%.0f %s" % (self.now - 100000.0, op))
        q.state_dump(self.state, self.now)

    def broken(self):
        q, now = self.q, self.now
        members = [j for j in q.jobs.values() if q.batch_member(j) and not j.dry]
        running, keys = {j.batch_key for j in members if j.state != "waiting"}, {j.batch_key for j in members}
        permits = {j.batch_key for j in members
                   if j.state != "waiting" or j.batch_grant or any(q.turn_live(j, h, now) for h in j.turn)}
        view = q.batch_view(now)
        lost = [j.id for j in self.jobs if j is not None and q.jobs.get(j.id) is not j]
        json.dumps(q.status(now), allow_nan=False)
        over = sum(max(0, sum(j.host == h if j.state == "running" else q.turn_live(j, h, now) for j in members)
                       - PART["overrides"].get(h, PART["default"])) for h in HOSTS)
        problems = [("MX-RUN", running) if len(running) > 1 else None,
                    ("MX-PERMIT", permits) if len(permits) > 1 else None,
                    ("MX-VIEW", view.holders) if len(view.holders) > 1 else None,
                    ("ID-UNIQ", lost) if lost else None,
                    ("OFFER-GC", q.offers) if self.trace[-1].split()[1] == "('tick'," and any(
                        key not in keys and not 0 <= now - at <= q.policy["grant_s"] for key, at in q.offers.items()) else None,
                    ("LATE-FIRST", self.trace[-1]) if self.jumped else None,
                    ("START-ONCE", q.counts["started"]) if q.counts["started"] != self.starts else None,
                    ("PART-CAP", over) if over > q.counts["order_breaks"] + q.counts.get("order_races", 0) else None,
                    ("SAVED", now - q.state_saved) if not 0 <= now - q.state_saved < 5 else None]
        return [p for p in problems if p]


class QueueModel(unittest.TestCase):
    def test_one_batch_unique_ids_and_saves_on_every_walk(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        for seed in range(WALKS):
            walk = Walk(seed, box.name + "/state.json")
            for _ in range(STEPS):
                walk.step()
                problems = walk.broken()
                if problems:
                    self.fail("seed %d: %s after\n  %s" % (seed, problems, "\n  ".join(walk.trace)))


class CpuFit(unittest.TestCase):
    """The evidence credit rule: one pure decision of measured busy, unseen jobs and the job's need."""
    FILL = 1.15

    def fit(self, *args, **kwargs):
        return ciq_rules.cpu_fit(*args, **kwargs)

    def test_an_empty_host_takes_any_one_job_when_half_idle_or_unread(self):
        for cores in (4, 10):
            for busy in (0.0, cores / 4, cores / 2):
                for need in (0.5, cores, 13.0, 40.0):
                    self.assertTrue(self.fit(cores, [], True, busy, 0.0, need, self.FILL), (cores, busy, need))
            self.assertTrue(self.fit(cores, [], False, 0.0, cores, 40.0, self.FILL))

    def test_the_empty_host_answer_decides_neither_two_jobs_nor_a_host_busy_with_other_work(self):
        self.assertFalse(self.fit(10, [], True, 1.0, 0.0, 12.0, self.FILL, single=False))
        self.assertTrue(self.fit(10, [], True, 1.0, 0.0, 10.0, self.FILL, single=False))
        self.assertFalse(self.fit(10, [], True, 6.0, 0.0, 8.0, self.FILL))
        self.assertTrue(self.fit(10, [], True, 6.0, 0.0, 5.5, self.FILL))

    def test_a_measurably_full_host_takes_nothing(self):
        self.assertFalse(self.fit(10, [], True, 10.0, 0.0, 0.1, self.FILL))
        self.assertFalse(self.fit(10, [(1.0, 1.0, True)], True, 10.5, 0.0, 0.1, 2.0))

    def test_each_unseen_job_counts_once_at_most_its_estimate_and_at_least_one_core(self):
        values = (None, 0.0, 0.5, 3.0, 9.0)
        for estimate in (0.2, 1.0, 4.0):
            for observed in values:
                for shown in (False, True):
                    jobs = [(estimate, observed, shown)]
                    credit = ciq_rules.cpu_credit(jobs)
                    self.assertGreaterEqual(credit, 0.0)
                    self.assertLessEqual(credit, max(estimate, 1.0))
                    self.assertEqual(credit == 0.0, shown or (observed or 0.0) >= max(estimate, 1.0))
                    for busy in (0.0, 4.0, 9.9):
                        for need in (0.5, 2.0, 6.0):
                            self.assertEqual(self.fit(10, jobs, True, busy, 0.0, need, self.FILL),
                                             busy + credit + need <= self.FILL * 10, (jobs, busy, need))

    def test_more_busy_more_need_or_one_more_job_never_admits_what_was_refused(self):
        grid = (0.0, 2.0, 5.0, 8.0, 10.0)
        jobs = [(3.0, 1.0, False), (0.5, None, False), (6.0, 6.0, True)]
        for fresh in (True, False):
            for count in range(len(jobs)):
                for busy in grid:
                    for need in (0.5, 3.0, 9.0):
                        refused = not self.fit(10, jobs[:count], fresh, busy, 1.0, need, self.FILL)
                        if refused:
                            self.assertFalse(self.fit(10, jobs[:count], fresh, busy + 1.0, 1.0, need, self.FILL))
                            self.assertFalse(self.fit(10, jobs[:count], fresh, busy, 1.0, need + 1.0, self.FILL))
                            self.assertFalse(self.fit(10, jobs[:count + 1], fresh, busy, 1.0, need, self.FILL))

    def test_with_no_reading_each_job_counts_once_at_its_estimate_up_to_the_cores(self):
        jobs = [(4.0, None, False), (0.2, None, True)]
        self.assertTrue(self.fit(10, jobs, False, 0.0, 1.0, 4.0, self.FILL))
        self.assertFalse(self.fit(10, jobs, False, 0.0, 1.0, 4.1, self.FILL))
        self.assertFalse(self.fit(10, jobs, False, 0.0, 1.0, 4.1, 3.0))

    def test_the_decision_reads_no_lane_batch_or_money_fact(self):
        import inspect
        self.assertEqual(list(inspect.signature(ciq_rules.cpu_fit).parameters),
                         ["cores", "jobs", "fresh", "busy", "other", "need", "fill", "single"])
        self.assertLessEqual(set(ciq_rules.cpu_fit.__code__.co_names), {"sum", "max", "cpu_credit"})
        self.assertLessEqual(set(ciq_rules.cpu_credit.__code__.co_names), {"sum", "max"})


class PartCapLabel(unittest.TestCase):
    def test_the_part_cap_of_a_suite_gate_is_a_class_wait_not_a_cpu_wait(self):
        import ciq_client
        self.assertEqual(ciq_client.why_of("suite gate: part cap %s suite:* 1/1" % T("{mini1}")), "class")
        self.assertEqual(ciq_client.why_of("CPU 9.0 + 3.0 > 10"), "cpu")


class CpuShadow(Overload460Base):
    host = T("{mini2}")

    def setUp(self):
        super().setUp()
        self.q.policy.update(sampler=True, minis=[self.host])
        self.q.policy["placement"] = dict(self.q.policy["placement"], warmup_s=15)

    def sample(self, t, busy, jobs=(), **extra):
        self.q.samples[self.host] = (t, dict({"t": t, "cores": 10, "cpu_busy": busy, "load1": 1.0, "other_cpu": 0.5,
                                              "jobs": list(jobs)}, **extra))

    def run_on_host(self, name, started, **extra):
        other = self.job(name, "work", **extra)
        self.q.take(other, self.host, started)
        return other

    def report(self, job, busy, **extra):
        return self.q.report(job, {self.host: fit(cpu=busy, cpu_at=self.now, **extra)}, self.now, cpu_gate=True)

    def rows(self, kind):
        return [row for row in self.log if row.get("ev") == kind]

    def test_a_client_sends_the_mean_cpu_estimate_and_an_old_client_sends_none(self):
        import ciq_client
        info = lambda job: ciq_client._info(dict({"job": "j", "cmd": "x"}, **job), "compute", None, False, False, 1000.0, [2], {})
        self.assertEqual(info({"reservation_cpus": 3.25})["cpu_mean"], 3.25)
        self.assertIsNone(info({})["cpu_mean"])
        self.assertEqual(self.job("new", cpu=8, cpu_mean=2.5).cpu_mean, 2.5)
        self.assertIsNone(self.job("old", cpu=8).cpu_mean)

    def test_the_estimate_and_the_shown_latch_survive_a_restart(self):
        other = self.run_on_host("other", self.now - 120, cpu=2, cpu_mean=1.5)
        self.sample(self.now, 3.0, [{"id": "other", "phase": "run", "start": self.now - 100, "cpu": 2.0}])
        self.report(self.job("x", cpu=1), 3.0)
        self.assertTrue(other.cpu_shown)
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        self.assertIs(self.q.state_dump(path, self.now, every_s=0.0), True)
        again = ciq.Queue(log=self.log.append)
        again.policy.update(sampler=True, minis=[self.host])
        self.assertEqual(again.state_load(path, self.now), 1)
        self.assertEqual((again.jobs["other"].cpu_mean, again.jobs["other"].cpu_shown), (1.5, True))

    def test_where_live_refuses_and_d_admits_one_row_per_job_and_host_a_minute(self):
        self.sample(self.now, 3.0)
        job = self.job("wide", "batch", cpu=8, cpu_mean=2.0)
        reply = self.report(job, 3.0)
        self.assertEqual(reply["deny"][self.host]["rule"], "cpu_busy")
        row, = self.rows("cpu_shadow")
        self.assertEqual({key: row[key] for key in ("job", "host", "live", "d", "need_old", "need_new", "mode", "shown")},
                         {"job": "wide", "host": self.host, "live": False, "d": True, "need_old": 8.0, "need_new": 2.0,
                          "mode": "sampler", "shown": 0})
        self.assertEqual((row["busy"], row["credit"]), (3.0, 0.0))
        self.now += 30
        self.sample(self.now, 3.0)
        self.report(job, 3.0)
        self.assertEqual(len(self.rows("cpu_shadow")), 1)
        self.now += 31
        self.sample(self.now, 3.0)
        self.report(job, 3.0)
        self.assertEqual(len(self.rows("cpu_shadow")), 2)

    def test_where_live_admits_and_d_refuses_the_live_turn_stands(self):
        self.run_on_host("other", self.now - 200, cpu=2, cpu_mean=6.0)
        self.sample(self.now, 6.0, [{"id": "other", "phase": "run", "start": self.now - 190, "cpu": 6.0}])
        job = self.job("small", cpu=2, cpu_mean=9.0)
        self.assertEqual(self.report(job, 6.0)["turn"], [self.host])
        row, = self.rows("cpu_shadow")
        self.assertEqual((row["live"], row["d"], row["busy"], row["shown"]), (True, False, 6.0, 1))

    def test_an_unseen_job_keeps_its_credit_until_a_reading_shows_it(self):
        other = self.run_on_host("other", self.now - 5, cpu=2, cpu_mean=5.0)
        self.sample(self.now, 4.0, [{"id": "other", "phase": "run", "start": self.now - 4, "cpu": 1.0}])
        self.report(self.job("x", "batch", cpu=8, cpu_mean=4.0), 4.0)
        self.assertFalse(other.cpu_shown)
        self.assertEqual(self.rows("cpu_shadow"), [])
        self.now += 2
        self.sample(self.now, 7.0, [{"id": "other", "phase": "run", "start": self.now - 6, "cpu": 4.0}])
        self.report(self.job("y", cpu=1, cpu_mean=1.0), 7.0)
        self.assertTrue(other.cpu_shown)
        self.now += 2
        self.sample(self.now, 7.0, [{"id": "other", "phase": "run", "start": self.now - 8, "cpu": 0.0}])
        self.report(self.job("z", cpu=1, cpu_mean=1.0), 7.0)
        self.assertTrue(other.cpu_shown)

    def test_the_latch_writes_one_row_that_says_what_set_it(self):
        self.run_on_host("seen", self.now - 10, cpu=2, cpu_mean=5.0)
        self.run_on_host("slow", self.now - 120, cpu=2, cpu_mean=5.0)
        self.sample(self.now, 6.0, [{"id": "seen", "phase": "run", "start": self.now - 8, "cpu": 4.5},
                                    {"id": "slow", "phase": "run", "start": self.now - 61, "cpu": 0.2}])
        self.report(self.job("x", cpu=1), 6.0)
        self.report(self.job("y", cpu=1), 6.0)
        self.assertEqual(sorted((row["job"], row["by"], row["after_s"]) for row in self.rows("cpu_shown")),
                         [("seen", "reading", 10.0), ("slow", "settle", 120.0)])

    def test_with_no_sampler_row_the_command_starts_a_set_up_bound_after_the_queue_start(self):
        self.sample(self.now - 60, 1.0)
        other = self.run_on_host("other", self.now - 61, cpu=2, cpu_mean=5.0)
        self.report(self.job("x", cpu=1), 1.0, cpu_jobs={"other": 0.1})
        self.assertFalse(other.cpu_shown)
        self.now += ciq_rules.SET_UP_BOUND_S
        self.report(self.job("y", cpu=1), 1.0, cpu_jobs={"other": 0.1})
        self.assertTrue(other.cpu_shown)

    def test_an_unseen_job_settles_sixty_seconds_after_its_command_starts(self):
        other = self.run_on_host("other", self.now - 120, cpu=2, cpu_mean=5.0)
        self.sample(self.now, 4.0, [{"id": "other", "phase": "setup", "start": self.now - 120, "cpu": 0.1}])
        self.report(self.job("x", cpu=1), 4.0)
        self.assertFalse(other.cpu_shown)
        self.now += 1
        self.sample(self.now, 4.0, [{"id": "other", "phase": "run", "start": self.now - 60, "cpu": 0.1}])
        self.report(self.job("y", cpu=1), 4.0)
        self.assertTrue(other.cpu_shown)

    def test_a_stale_sampler_reads_the_probe_of_the_pass(self):
        self.sample(self.now - 60, 1.0)
        job = self.job("wide", "batch", cpu=8, cpu_mean=2.0)
        reply = self.report(job, 3.0)
        self.assertEqual(reply["deny"][self.host]["why"], "CPU placement: no fresh measurement")
        row, = self.rows("cpu_shadow")
        self.assertEqual((row["live"], row["d"], row["mode"], row["busy"]), (False, True, "probe", 3.0))

    def test_with_no_reading_at_all_d_answers_blind(self):
        self.sample(self.now - 60, 1.0)
        self.run_on_host("other", self.now - 5, cpu=2, cpu_mean=3.0)
        reply = self.q.report(self.job("wide", "batch", cpu=8, cpu_mean=2.0), {self.host: fit(cpu=3.0)}, self.now,
                              cpu_gate=True)
        self.assertEqual(reply["deny"][self.host]["why"], "CPU placement: no fresh measurement")
        row, = self.rows("cpu_shadow")
        self.assertEqual((row["live"], row["d"], row["mode"]), (False, True, "blind"))
        self.now += 61
        self.q.report(self.job("huge", "batch", cpu=8, cpu_mean=9.0), {self.host: fit(cpu=3.0)}, self.now, cpu_gate=True)
        row = self.rows("cpu_shadow")[-1]
        self.assertEqual((row["job"], row["live"], row["d"], row["mode"]), ("huge", False, False, "blind"))

    def test_an_error_in_the_shadow_logs_and_never_changes_the_answer(self):
        self.sample(self.now, 3.0)
        calm = self.report(self.job("calm", "batch", cpu=8, cpu_mean=2.0), 3.0)
        original = ciq_rules.shadow_rows
        ciq_rules.shadow_rows = lambda *args, **kwargs: 1 / 0
        self.addCleanup(setattr, ciq_rules, "shadow_rows", original)
        broken = self.report(self.job("broken", "batch", cpu=8, cpu_mean=2.0), 3.0)
        self.assertEqual((broken["turn"], broken["deny"][self.host]["why"]), (calm["turn"], calm["deny"][self.host]["why"]))
        error, = self.rows("cpu_shadow_error")
        self.assertEqual((error["job"], error["host"]), ("broken", self.host))
        self.assertIn("ZeroDivisionError", error["error"])
        small = self.job("small", cpu=1)
        self.assertEqual(self.report(small, 3.0)["turn"], [self.host])
        self.report(small, 3.0)
        self.assertEqual([row["job"] for row in self.rows("cpu_shadow_error")], ["broken", "small"])

    def test_a_memory_credit_refusal_is_a_shadow_row_only(self):
        self.run_on_host("other", self.now - 5, cpu=1, mem_gb=6.0)
        self.sample(self.now, 1.0, [{"id": "other", "phase": "run", "start": self.now - 4, "cpu": 0.5, "mem_gb": 1.0}],
                    mem_gb=16.0, mem_free_gb=12.0)
        job = self.job("big", cpu=1, mem_gb=6.0)
        self.assertEqual(self.report(job, 1.0)["turn"], [self.host])
        row, = self.rows("mem_shadow")
        self.assertEqual({key: row[key] for key in ("job", "host", "d", "used_gb", "credit_gb", "need_gb", "total_gb")},
                         {"job": "big", "host": self.host, "d": False, "used_gb": 4.0, "credit_gb": 5.0, "need_gb": 6.0,
                          "total_gb": 16.0})
        self.assertEqual(self.rows("cpu_shadow"), [])


class SaturatedTime(unittest.TestCase):
    def test_the_hour_counts_the_seconds_of_a_full_host_after_one_full_minute(self):
        hour = ciq.ScoreboardHour(36000)
        for _ in range(70):
            hour.observe("mini", 1.0, 0.0, 10, 9.9, None)
        hour.observe("mini", 1.0, 0.0, 10, 5.0, None)
        for _ in range(59):
            hour.observe("mini", 1.0, 0.0, 10, 10.0, None)
        self.assertEqual(hour.snapshot(36200, [], 300)["hosts"]["mini"]["saturated_s"], 10.0)


if __name__ == "__main__":
    unittest.main()
