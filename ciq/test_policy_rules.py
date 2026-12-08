"""Check queue policy rules against a fixture or an explicit CIQ_POLICY file.

Check a live copy with CIQ_POLICY=<path> python3 test_policy_rules.py.
"""
import os as _os
_os.environ.setdefault("COMPUTE_SITE_CONFIG", _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "testdata", "site.json"))
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ciq_rules

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / ".ci" / "testdata" / "policy.json"
if not FIXTURE.is_file():
    FIXTURE = HERE / "testdata" / "policy.json"
POLICY = Path(os.environ.get("CIQ_POLICY", FIXTURE))


drift = ciq_rules.rule_drift


class PolicyRules(unittest.TestCase):
    def test_drift_finds_a_changed_key(self):
        policy = {"hold": {"lanes": ["hotfix", "gate"]},
                  "_rules": {"r": {"owner": "x", "rule": "y", "keys": {"hold.lanes": ["hotfix", "gate", "release"]}}}}
        self.assertEqual(drift(policy), [("r", "hold.lanes", ["hotfix", "gate", "release"], ["hotfix", "gate"])])
        policy["hold"]["lanes"].append("release")
        self.assertEqual(drift(policy), [])

    def test_live_policy_has_no_dead_key_and_no_rule_text_that_disagrees(self):
        policy = json.loads(POLICY.read_text(encoding="utf-8"))
        rules = policy.get("_rules") or {}
        overflow_rule = "overflow" if "overflow" in rules else "cloudvm"
        self.assertTrue(rules[overflow_rule].get("owner") and rules[overflow_rule].get("rule")
                        and rules[overflow_rule].get("keys"))
        self.assertEqual(ciq_rules.policy_notes(policy), [])
        self.assertNotIn("burst", policy)

    def test_rule_text_that_names_a_dead_key_or_another_value_is_named(self):
        policy = {"turns": {"backfill": False}, "hold": {"enabled": True},
                  "_rules": {"backfill": {"keys": {"turns.backfill": True}},
                             "hold": {"keys": {"hold.enabled": True}},
                             "missing": {"keys": {"lanes.gate": 60}}}}
        self.assertEqual(ciq_rules.policy_notes(policy), [
            "policy key hold is deleted: it does nothing; drop it",
            "_rules.hold names deleted keys hold.enabled: the code does not do what it says; drop it",
            "_rules.backfill says turns.backfill = true, the policy has false: the text disagrees with the policy",
            "_rules.missing says lanes.gate = 60, the policy has nothing: the text disagrees with the policy"])

    def test_dead_keys_under_any_provider_are_named(self):
        policy = {"overflow_providers": {"decider": "queue", "providers": {
            "a": {"cost": {}, "limits": {"max_running": 0, "day_starts": {}}}, "b": {"label": "B"}}}}
        self.assertEqual(ciq_rules.policy_notes(policy), [
            "policy key overflow_providers.decider is deleted: it does nothing; drop it",
            "policy key overflow_providers.providers.a.cost is deleted: it does nothing; drop it",
            "policy key overflow_providers.providers.a.limits.max_running is deleted: it does nothing; drop it"])

    def test_drift_compares_a_list_rule_as_a_whole(self):
        rule = [{"provider": "lease1", "shapes": ["|"], "lanes": {"gate": 60}},
                {"provider": "lease1", "shapes": ["x|y-"], "lanes": {"batch": 900}}]
        policy = {"overflow_providers": {"rules": json.loads(json.dumps(rule))},
                  "_rules": {"overflow": {"owner": "o", "rule": "r", "keys": {"overflow_providers.rules": rule}}}}
        self.assertEqual(drift(policy), [])
        policy["overflow_providers"]["rules"][1]["lanes"]["batch"] = 300
        self.assertEqual([row[:2] for row in drift(policy)], [("overflow", "overflow_providers.rules")])

    def test_live_overflow_rule_matches_the_rollout(self):
        """The live overflow rule (rule R085: one provider, every lane with its start target; live-config pin).
        After the policy migration of the provider block; before it: the old block, which the migration
        turns into the same rule."""
        policy = json.loads(POLICY.read_text(encoding="utf-8"))
        lanes = {"hotfix": 10, "gate": 60, "revert": 60, "release": 60, "work": 10, "batch": 300}
        block = policy.get("overflow_providers") or {}
        if isinstance(block.get("providers"), dict):
            provider = block["order"][0]
            self.assertEqual(block["order"], [provider])
            self.assertEqual([(rule["provider"], rule["shapes"], rule["lanes"]) for rule in block["rules"]],
                             [(provider, ["|"], lanes)])
            settings = block["providers"][provider]
            self.assertTrue(settings["plugin"] and settings["config"])
            self.assertEqual(settings["limits"]["day_starts"], {"open_at": 20, "close_under": 10, "sample_max_age_s": 300})
            self.assertNotIn("funding", settings)
            self.assertEqual(policy["_rules"]["overflow"]["keys"]["overflow_providers.rules"], block["rules"])
            return
        old = [value for key, value in policy.items() if key.endswith("_cost") and isinstance(value, dict)]
        self.assertEqual(len(old), 1)
        self.assertEqual(old[0]["only"], [{"shapes": ["|"], "lanes": list(lanes)}])
        self.assertEqual(old[0]["included_plan"]["start_target_s"], lanes)


class RuleRegistry(unittest.TestCase):
    """STRICT-RULES-ROOT step 3: every registry rule names its harm, signal, trigger and owner."""

    def test_the_registry_validates(self):
        self.assertEqual(ciq_rules.validate(), [])

    def test_a_rule_without_harm_fails(self):
        rule = dict(ciq_rules.RULES[0], id="test_rule", harm=None)
        self.assertIn(("test_rule", "missing harm"), ciq_rules.validate([rule]))
        for key in ("harm_signal", "trigger", "owner"):
            rule = dict(ciq_rules.RULES[0], id="test_rule", **{key: ""})
            self.assertIn(("test_rule", "missing " + key), ciq_rules.validate([rule]))

    def test_deleted_policy_keys_are_named_for_the_operator_to_drop(self):
        policy = {"whole": {"hosts": ["mini1"], "session_lanes": [], "drain_max_s": 1500},
                  "_rules": {"keep_and_drain": {"keys": {}}}, "rules": {"mem_used": {"mode": "shadow"}}}
        self.assertEqual(ciq_rules.check_policy(policy), [])
        self.assertEqual(ciq_rules.policy_notes(policy), [
            "policy key rules is deleted: it does nothing; drop it",
            "policy key whole.session_lanes is deleted: it does nothing; drop it",
            "policy key whole.drain_max_s is deleted: it does nothing; drop it",
            "policy key _rules.keep_and_drain is deleted: it does nothing; drop it"])
        self.assertEqual(ciq_rules.policy_notes({"whole": {"hosts": []}}), [])

    def test_placement_caps_validate_lane_names_and_values(self):
        field = "placement.need_cap_by_lane"
        valid = {"placement": {"need_cap_by_lane": {"gate": 4.0, "batch": 6.0, "work": 0}}}
        self.assertEqual(ciq_rules.check_policy(valid), [])
        invalid = {"placement": {"need_cap_by_lane": {"gte": 4.0, "batch": -1, "release": True}}}
        self.assertEqual({key for key, _ in ciq_rules.check_policy(invalid)},
                         {field + ".gte", field + ".batch", field + ".release"})
        self.assertEqual([key for key, _ in ciq_rules.check_policy({"placement": {"need_cap_by_lane": []}})],
                         [field])

    def test_live_policy_follows_the_registry(self):
        self.assertEqual(ciq_rules.check_policy(json.loads(POLICY.read_text(encoding="utf-8"))), [])


class PolicySource(unittest.TestCase):
    def test_host_policy_is_used_only_when_requested(self):
        with tempfile.TemporaryDirectory() as home:
            policy = Path(home) / ".local" / "share" / "ciq" / "policy.json"
            policy.parent.mkdir(parents=True)
            policy.write_text(json.dumps({"burst": {}}), encoding="utf-8")
            env = dict(os.environ, HOME=home)
            env.pop("CIQ_POLICY", None)
            command = [sys.executable, "-B", __file__, "PolicyRules", "RuleRegistry"]

            default = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertNotIn("skipped", default.stderr)

            override = subprocess.run(command, env=dict(env, CIQ_POLICY=str(policy)),
                                      capture_output=True, text=True, timeout=15)
            self.assertEqual(override.returncode, 1, override.stderr)
            self.assertIn("FAIL: test_live_overflow_rule_matches_the_rollout", override.stderr)

            policy.unlink()
            default = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertNotIn("skipped", default.stderr)


class ModeCommand(unittest.TestCase):
    """`ciq mode WORD` rewrites policy.json, unless heavy-site-private's deploy owns it through a link."""

    def setUp(self):
        box = tempfile.TemporaryDirectory(prefix="ciq-mode-")
        self.addCleanup(box.cleanup)
        self.dir = box.name
        self.policy = os.path.join(self.dir, "policy.json")

    def mode(self, *words):
        return subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "ciq.py"), "mode", *words], capture_output=True,
                              text=True, env=dict(os.environ, CIQ_DIR=self.dir, COMPUTE_SITE_CONFIG=os.environ["COMPUTE_SITE_CONFIG"]))

    def test_a_deployed_link_is_refused_and_left_alone(self):
        os.makedirs(os.path.join(self.dir, "policies"))
        target = os.path.join(self.dir, "policies", "abc123.json")
        with open(target, "w") as stream:
            json.dump({"mode": "order", "_rules": {}}, stream)
        os.symlink("policies/abc123.json", self.policy)
        with open(target, "rb") as stream:
            before = stream.read()
        done = self.mode("shadow")
        self.assertEqual((done.returncode, done.stdout), (3, ""), done.stderr)
        for text in ("REFUSED", "heavy-site-private", "/bin/sh <folder>/ciq/deploy_policy.sh",
                     "touch " + os.path.join(self.dir, "OFF")):
            self.assertIn(text, done.stderr)
        self.assertEqual(os.readlink(self.policy), "policies/abc123.json")
        with open(target, "rb") as stream:
            self.assertEqual(stream.read(), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["policies", "policy.json"])
        shown = self.mode()
        self.assertEqual((shown.returncode, shown.stdout), (0, "mode=order\n"), shown.stderr)

    def test_a_regular_file_is_rewritten(self):
        with open(self.policy, "w") as stream:
            json.dump({"mode": "order", "fresh_s": 30}, stream)
        done = self.mode("shadow")
        self.assertEqual((done.returncode, done.stdout), (0, "mode=shadow\n"), done.stderr)
        self.assertFalse(os.path.islink(self.policy))
        with open(self.policy) as stream:
            self.assertEqual(json.load(stream), {"mode": "shadow", "fresh_s": 30})

    def test_an_unknown_word_writes_nothing(self):
        with open(self.policy, "w") as stream:
            json.dump({"mode": "order"}, stream)
        done = self.mode("fast")
        self.assertEqual(done.returncode, 2, done.stderr)
        with open(self.policy) as stream:
            self.assertEqual(json.load(stream), {"mode": "order"})


if __name__ == "__main__":
    unittest.main()
