#!/usr/bin/python3
"""Print the effective configuration of a router tree as JSON, or compare two trees.

  tools/effective_config.py dump TREE            module constants, deploy constants and the merged routing config
  tools/effective_config.py diff OLD_TREE NEW_TREE

The dump imports the tree's modules in a child process with the live routing.json (COMPUTE_ROUTING_CONFIG
names one on a host with none installed). It records every module-level constant that is JSON data (str, number, bool, None, list,
tuple, dict, set, frozenset, compiled pattern). A diff lists changed, removed and added names. The proof of a
refactor that keeps behaviour: no changed and no removed name except the ones the change names on purpose.
It writes nothing.
"""
import json
import os
import subprocess
import sys

MODULES = ("heavy", "cleanup", "placement", "peak_admission", "unit_batch_admission", "revert_priority", "gate_capacity",
           "home_work", "mini_watch", "remote.cr_remote", "outside", "outside_job")

CHILD = r'''
import importlib.util, json, os, re, sys, types
tree, modules = sys.argv[1], sys.argv[2].split(",")
sys.path.insert(0, os.path.join(tree, "router"))
sys.path.insert(0, os.path.join(tree, "router", "remote"))

def plain(value, depth=0):
    if depth > 8:
        raise TypeError("deep")
    if isinstance(value, re.Pattern):
        return {"pattern": value.pattern, "flags": value.flags}
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return {"bytes": value.decode("utf-8", "replace")}
    if isinstance(value, (list, tuple)):
        return [plain(v, depth + 1) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((plain(v, depth + 1) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    if isinstance(value, dict):
        return {str(k): plain(v, depth + 1) for k, v in value.items()}
    raise TypeError(type(value).__name__)

out = {}
for name in modules:
    try:
        module = importlib.import_module(name)
    except Exception as error:
        out[name] = {"__import_error__": "%s: %s" % (type(error).__name__, error)}
        continue
    consts = {}
    for key, value in vars(module).items():
        if key.startswith("__") or isinstance(value, (types.ModuleType, types.FunctionType, type)):
            continue
        try:
            consts[key] = plain(value)
        except TypeError:
            continue
    out[name] = consts
spec = importlib.util.spec_from_file_location("deploy_under_test", os.path.join(tree, "deploy.py"))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
out["deploy"] = {key: plain({k: str(v) for k, v in getattr(deploy, key).items()} if key == "SECTIONS" else getattr(deploy, key))
                 for key in ("SECTIONS", "EXCLUDE", "STATE_GUARD", "STATE_MARKERS", "CANONICAL_ORIGIN", "DEFAULT_ENROLLED",
                             "BASE_REL")}
heavy = sys.modules.get("heavy")
if heavy is not None:
    out["routing"] = plain(heavy.load_cfg())
print(json.dumps(out, sort_keys=True, indent=1).replace(json.dumps(tree)[1:-1], "<tree>"))
'''

# Values that differ between two dumps for reasons outside the code (time, process, temp names).
VOLATILE = {"heavy.QUIET", "heavy._INFRA_ATTEMPT", "heavy._CODE_STAMP", "heavy._CODE_HASHES", "heavy.START_TS", "heavy._RR"}


def dump(tree):
    tree = os.path.abspath(tree)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, "-c", CHILD, tree, ",".join(MODULES)], capture_output=True, text=True,
                            env=env, cwd=tree, timeout=120)
    if result.returncode:
        raise SystemExit("dump of %s failed:\n%s" % (tree, result.stderr[-2000:]))
    return json.loads(result.stdout)


def flatten(data):
    out = {}
    for section, values in data.items():
        if section == "routing":
            out["routing"] = values
            continue
        for key, value in values.items():
            out[section + "." + key] = value
    return out


def diff(old, new):
    a, b = flatten(old), flatten(new)
    changed = sorted(k for k in a if k in b and a[k] != b[k] and k not in VOLATILE)
    removed = sorted(k for k in a if k not in b)
    added = sorted(k for k in b if k not in a)
    return {"changed": {k: {"old": a[k], "new": b[k]} for k in changed}, "removed": removed,
            "added": {k: b[k] for k in added}, "same": len([k for k in a if k in b and a[k] == b[k]])}


def main(argv):
    if len(argv) == 2 and argv[0] == "dump":
        print(json.dumps(dump(argv[1]), sort_keys=True, indent=1))
        return 0
    if len(argv) == 3 and argv[0] == "diff":
        report = diff(dump(argv[1]), dump(argv[2]))
        print(json.dumps(report, sort_keys=True, indent=1))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
