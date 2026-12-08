"""Every routing config key that the router reads without a default is in the template.

The scan parses the router modules and follows the routing config (a `cfg` parameter, `self.cfg`, `load_cfg()`)
and the names assigned from its sections. A read is `x["key"]` (no default) or `x.get("key", ...)` (a default).
A read with no default must name a key of config/routing.example.json, or a path in OPTIONAL (the code sets or
checks it before it reads it). A `machines["*"]` read must be a key of every template host.
"""
import ast
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "router"))
import system_config

TEMPLATE = os.path.join(ROOT, "config", "routing.example.json")
DEMO_SYSTEM = os.path.join(ROOT, "examples", "demo", "system.json")

# Optional by design: paths (and everything below them) that the code reads with no default only after it has set
# them or checked them. Keep this list short; a new key should have a default in the code or be in the template.
OPTIONAL = {
    ("*",): "config-check reads a top-level key only after `key in cfg`",
    ("sync", "copy_hygiene"): "refresh_copy_hygiene() sets it from its defaults before use",
    ("services", "*"): "only the names that a job passes with --services",
    ("disk_gate",): "read only after an isinstance check",
    ("land_dry",): "read only when the land_dry rule matches (it is off without the section)",
    ("mini_alerts",): "read only when mini_alerts.enabled is true",
}
# Names that hold the routing config at the start of a function.
ROOT_NAMES = {"cfg"}
# Calls that return the routing config.
ROOT_CALLS = {"load_cfg", "apply_platform", "apply_caller_overlay"}
WILD = "*"


def literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class Scan(ast.NodeVisitor):
    """Reads of the routing config: {(path, has_default): [file:line, ...]}."""

    def __init__(self, name):
        self.name = name
        self.reads = {}
        self.aliases = [{}]

    def note(self, path, default, node):
        self.reads.setdefault((path, default), []).append("%s:%d" % (self.name, node.lineno))

    def resolve(self, node, record=True):
        """(path, defaulted) of an expression that is the routing config or a part of it, else None."""
        if isinstance(node, ast.Name):
            return self.aliases[-1].get(node.id)
        if isinstance(node, ast.Attribute) and node.attr == "cfg" and isinstance(node.value, ast.Name) \
                and node.value.id == "self":
            return (), False
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ROOT_CALLS:
            return (), False
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict" and node.args:
            return self.resolve(node.args[0], record)
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            base = self.resolve(node.values[0], record)
            return (base[0], True) if base else None
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            base = self.resolve(node.value, record)
            if base is None:
                return None
            key = literal(node.slice)
            path = base[0] + (key if key is not None else WILD,)
            if record:
                self.note(path, base[1], node)
            return path, base[1]
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" \
                and node.args:
            base = self.resolve(node.func.value, record)
            if base is None:
                return None
            key = literal(node.args[0])
            path = base[0] + (key if key is not None else WILD,)
            if record:
                self.note(path, True, node)
            return path, True
        return None

    def function(self, node):
        scope = {}
        params = [a.arg for a in node.args.args + node.args.kwonlyargs]
        for name in ROOT_NAMES & set(params):
            scope[name] = ((), False)
        # A function that binds `cfg` to something else uses the name for another dict.
        for child in ast.walk(node):
            if isinstance(child, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ROOT_NAMES
                                                      for t in child.targets):
                self.aliases.append(scope)
                is_root = self.resolve(child.value, record=False) == ((), False)
                self.aliases.pop()
                if not is_root:
                    for target in child.targets:
                        if isinstance(target, ast.Name):
                            scope.pop(target.id, None)
        self.aliases.append(scope)
        self.generic_visit(node)
        self.aliases.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = function

    def visit_Assign(self, node):
        found = self.resolve(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name) and (target.id not in ROOT_NAMES or found == ((), False)):
                if found is not None:
                    self.aliases[-1][target.id] = found
                else:
                    self.aliases[-1].pop(target.id, None)
        self.visit(node.value)

    def visit_For(self, node):
        it = node.iter
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr in ("items", "values"):
            base = self.resolve(it.func.value)
            if base is not None:
                target = node.target
                if it.func.attr == "items" and isinstance(target, ast.Tuple) and len(target.elts) == 2:
                    target = target.elts[1]
                if isinstance(target, ast.Name):
                    self.aliases[-1][target.id] = (base[0] + (WILD,), base[1])
        self.generic_visit(node)

    def visit_Subscript(self, node):
        if self.resolve(node) is None:
            self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get" and self.resolve(node) is not None:
            for arg in node.args[1:]:
                self.visit(arg)
            return
        self.generic_visit(node)


def scan_source(source, name="<source>"):
    scan = Scan(name)
    scan.visit(ast.parse(source))
    return scan.reads


def router_modules():
    return sorted(glob.glob(os.path.join(ROOT, "router", "*.py")))


def has_path(node, path):
    if not path:
        return True
    if not isinstance(node, dict):
        return False
    head, rest = path[0], path[1:]
    if head == WILD:
        values = [v for k, v in node.items() if not k.startswith("_")]
        return bool(values) and all(has_path(v, rest) for v in values)
    return head in node and has_path(node[head], rest)


def missing(reads, template):
    """Reads with no default whose path is not in the template: {dotted path: [places]}."""
    out = {}
    for (path, default), places in reads.items():
        if default or any(path[:len(p)] == p for p in OPTIONAL) or has_path(template, path):
            continue
        out.setdefault(".".join(path), []).extend(places)
    return out


class ConfigKeys(unittest.TestCase):
    def setUp(self):
        self.template = system_config.read_routing(TEMPLATE)

    def test_every_key_read_without_a_default_is_in_the_template(self):
        reads = {}
        for path in router_modules():
            with open(path) as stream:
                for key, places in scan_source(stream.read(), os.path.relpath(path, ROOT)).items():
                    reads.setdefault(key, []).extend(places)
        self.assertTrue(any(path == ("machines",) for path, _ in reads), "the scan found no config reads")
        self.assertEqual(missing(reads, self.template), {})

    def test_the_built_in_defaults_have_every_key_read_without_a_default(self):
        """A fleet with only a system file (the demo's, or one that `heavy host add` wrote) and no routing.json, or a
        one-key routing.json, runs on the built-in defaults of config/defaults.json: a job must not stop on a missing
        key."""
        reads = {}
        for path in router_modules():
            with open(path) as stream:
                for key, places in scan_source(stream.read(), os.path.relpath(path, ROOT)).items():
                    reads.setdefault(key, []).extend(places)
        for routing in (None, {"version": 1, "local_fallback": False}):
            with self.subTest(routing=routing), tempfile.TemporaryDirectory() as folder:
                shutil.copy(DEMO_SYSTEM, os.path.join(folder, "system.json"))
                path = os.path.join(folder, "routing.json")
                if routing is not None:
                    with open(path, "w") as stream:
                        json.dump(routing, stream)
                found = missing(reads, system_config.read_routing(path))
                found.pop("machines.*.tailscale_ip", None)    # read only for a job with --services
                self.assertEqual(found, {})

    def test_the_scan_finds_a_new_key_with_no_default(self):
        source = '''
def a(cfg):
    th = cfg["sync"]
    for name, m in cfg["machines"].items():
        m["brand_new_host_key"]
    return th["brand_new_threshold"], cfg.get("optional_key", 3), (cfg.get("pro") or {}).get("x")

def b(other):
    cfg = other.get("seeds") or {}
    return cfg["not_the_routing_config"]
'''
        found = missing(scan_source(source), self.template)
        self.assertEqual(set(found), {"machines.*.brand_new_host_key", "sync.brand_new_threshold"})

    def test_the_template_is_neutral(self):
        with open(TEMPLATE) as stream:
            text = stream.read()
        self.assertNotIn('"_note', text)
        self.assertNotIn("providers", self.template)        # heavy's config names no outside runner
        self.assertNotIn("cloudvm", {key.lower() for key in self.template})
        for name, machine in self.template["machines"].items():
            self.assertTrue(machine["ssh_host"].endswith(".example.invalid"), name)


if __name__ == "__main__":
    unittest.main()
