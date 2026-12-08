"""STRICT-RULES-ROOT step 7: heavy's part cap, 85 % memory guard and probe check take the mode of
CIQ's rule registry. In enforce (the live mode) every decision is as before; in shadow heavy skips its own check.

This file is in tests/ and not in router/: deploy.py refuses a new file in a managed section after enrollment.
"""
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import heavy  # noqa: E402
import sys as _s, pathlib as _p; _s.path.append(str(next(d / "router" for d in _p.Path(__file__).resolve().parents if (d / "router" / "site_names.py").is_file()))); from site_names import T  # noqa: E402,E702  (real names: the site file's names)

PART = T("suite gate: part cap {mini1} {app}-batch-* 3/3")
USED = "memory guard: used 87.5% (app + wired + compressor) > 85%"
SHADOW = {"suite_part_cap": [r"part cap \S+ "], "mem_used": [r"memory guard(?: \(queue\))?: used (-?[0-9.]+)%"],
          "probe_missing": [r"host probe unavailable"]}


class Client(object):
    REPORT_KEYS = ("cpu_at", "memory_guard", "router_guards")

    def __init__(self, reply):
        self.reply, self._S, self.sent = reply, {"reply": None}, None

    def report(self, job, cls, forced, hard_pin, dry, started, want, candidates, reasons, incapable, slotless, probes):
        self.sent = probes
        self._S["reply"] = self.reply
        return self.reply

    @staticmethod
    def why_of(text):
        return "class"

    def deny_reason(self, name):
        return "queue: an earlier job goes first"


class Modes(unittest.TestCase):
    def setUp(self):
        for patch in (mock.patch.object(heavy, "_GATE_JOB", {"job": "j1"}),
                      mock.patch.object(heavy, "queue_note", lambda *a, **k: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def client(self, shadow=None, mode="order", turn=(T("{mini1}"),), guards=True):
        reply = {"mode": mode, "turn": list(turn), "router_shadow": shadow or {}}
        if guards:
            reply["router_guards"] = True
        return Client(reply)

    def test_part_facts_share_heavys_prefix_lane_and_host_limit(self):
        host = T("{mini1}")
        cfg = {"part_caps": [{"task_prefix": "suite:sub:", "lanes": ["batch"], "per_host": 3,
                              "per_host_overrides": {host: "2"}},
                             {"task_prefix": "suite:", "lanes": ["batch"], "per_host": 1}]}
        task = "suite:sub:one"
        part = heavy.fleet_config.part_cap_facts(cfg, task, "batch")
        rule, cap = heavy.part_cap_limit(host, cfg, task=task, lane="batch")
        self.assertEqual(json.loads(json.dumps(part)),
                         {"groups": ["suite:sub:", "suite:"], "group": rule["task_prefix"], "default": 3,
                          "overrides": {host: cap}})
        self.assertEqual(cap, 2)
        self.assertEqual(heavy.fleet_config.part_cap_facts(cfg, task, "work"), {"groups": part["groups"]})
        self.assertEqual(heavy.part_cap_limit(host, cfg, task=task, lane="work"), (None, 0))
        self.assertIsNone(heavy.fleet_config.part_cap_facts(cfg, "other:suite:sub:one", "batch"))

    def test_shadowed_texts_come_from_the_reply(self):
        with mock.patch.object(heavy, "ciq_client", self.client(SHADOW)) as client:
            client._S["reply"] = client.reply
            self.assertTrue(heavy.ciq_shadowed(PART))
            self.assertTrue(heavy.ciq_shadowed(USED))
            self.assertTrue(heavy.ciq_shadowed("host probe unavailable"))
            self.assertFalse(heavy.ciq_shadowed("memory guard: no mem_used_pct reading (max_used_pct 85 set); not admitting"))
            self.assertFalse(heavy.ciq_shadowed("CPU busy 100.00% is at or above 100%"))
        with mock.patch.object(heavy, "ciq_client", self.client({})) as client:
            client._S["reply"] = client.reply
            self.assertFalse(heavy.ciq_shadowed(PART))
        with mock.patch.object(heavy, "ciq_client", None):
            self.assertFalse(heavy.ciq_shadowed(PART))

    def test_the_part_cap_goes_to_ciq_as_a_router_guard(self):
        client = self.client()
        heavy._GATE_JOB["router_guards"] = {T("{mini1}"): [PART]}
        candidates, reasons = [(0.5, T("{mini1}"))], {T("{mini1}"): PART}
        with mock.patch.object(heavy, "ciq_client", client):
            reply = heavy.ciq_pass("compute", None, False, None, 0.0, (2, 1), candidates, reasons, {}, [],
                                   {T("{mini1}"): {"cpu_busy": 1.0, "ncpu": 10}}, cfg={})
            heavy.drop_router_guard_candidates(candidates, reasons, reply)
        self.assertEqual(client.sent[T("{mini1}")]["router_guards"], [{"why": "class", "msg": PART}])
        self.assertEqual(candidates, [(0.5, T("{mini1}"))])          # CIQ gave the turn: its rule decided

    def test_without_the_queue_decision_heavys_refusal_holds(self):
        heavy._GATE_JOB["router_guards"] = {T("{mini1}"): [PART]}
        for placement in (None, {"mode": "shadow"}, {"mode": "order"}):
            candidates, reasons = [(0.5, T("{mini1}")), (0.4, T("{mini3}"))], {}
            heavy.drop_router_guard_candidates(candidates, reasons, placement)
            self.assertEqual(candidates, [(0.4, T("{mini3}"))], placement)
            self.assertEqual(reasons[T("{mini1}")], PART)

    def test_the_85_percent_guard_in_enforce_and_in_shadow(self):
        sample = {"mem_used_pct": 87.5}
        with mock.patch.object(heavy, "memory_use_sample", return_value=(87.5, 85, "")), \
                mock.patch.object(heavy, "memory_used_checks", return_value=[["gt", 87.5, 85, USED]]):
            with mock.patch.object(heavy, "ciq_client", self.client({})) as client:
                client._S["reply"] = client.reply
                self.assertEqual(heavy.memory_used_block(T("{mini1}"), sample, {}), USED)
            with mock.patch.object(heavy, "ciq_client", self.client(SHADOW)) as client:
                client._S["reply"] = client.reply
                self.assertIsNone(heavy.memory_used_block(T("{mini1}"), sample, {}))

    def test_probe_missing_in_shadow_uses_a_bounded_last_good_sample(self):
        good = {"runner": "v1", "ncpu": 10}
        with mock.patch.object(heavy, "_read_probe_cache", return_value={"last_good": good, "good_t": 1000.0}), \
                mock.patch.object(heavy, "probe_cache_file", return_value="x"), \
                mock.patch.object(heavy, "runner_version", return_value="v1"):
            self.assertEqual(heavy.last_good_probe(T("{mini1}"), {}, heavy.PROBE_SHADOW_MAX_AGE_S, now=1500.0), good)
            self.assertIsNone(heavy.last_good_probe(T("{mini1}"), {}, heavy.PROBE_SHADOW_MAX_AGE_S, now=1700.0))

    def test_last_good_sample_needs_the_same_runner(self):
        sample = {"last_good": {"runner": "good"}, "good_t": 100.0}
        with mock.patch.object(heavy, "_read_probe_cache", return_value=sample), \
                mock.patch.object(heavy, "probe_cache_file", return_value="x"), \
                mock.patch.object(heavy, "runner_version", return_value="new"):
            self.assertIsNone(heavy.last_good_probe(T("{mini1}"), {}, heavy.PROBE_STALE_OK_S, now=101))

    def test_an_old_client_keeps_the_old_path(self):
        class Old(Client):
            REPORT_KEYS = ("cpu_at",)
        with mock.patch.object(heavy, "ciq_client", Old({})):
            self.assertFalse(heavy.ciq_router_guards_supported())
        with mock.patch.object(heavy, "ciq_client", Client({})):
            self.assertTrue(heavy.ciq_router_guards_supported())


if __name__ == "__main__":
    unittest.main()
