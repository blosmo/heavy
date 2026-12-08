"""deploy.py's usage text names every option and exit code that deploy.py has."""
import ast
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def source():
    with open(os.path.join(ROOT, "deploy.py"), encoding="utf-8") as stream:
        return ast.parse(stream.read())


def options(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "add_argument":
            hidden = any(k.arg == "help" and getattr(k.value, "attr", None) == "SUPPRESS" for k in node.keywords)
            if not hidden:
                found.update(a.value for a in node.args if isinstance(a, ast.Constant) and a.value.startswith("--"))
    return found


def exit_codes(tree):
    found = {1}
    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and type(node.value.value) is int:
            found.add(node.value.value)
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "exit_code" for t in node.targets):
            found.add(node.value.value)
    return found


class Usage(unittest.TestCase):
    def test_usage_names_every_flag_and_exit_code(self):
        tree = source()
        usage = ast.get_docstring(tree)
        named = set(re.findall(r"--[a-z][a-z-]*", usage))
        self.assertEqual(sorted(options(tree) - named), [])
        documented = {int(code) for code in re.findall(r"(\d+) [a-z]", usage.split("exit codes:", 1)[1])}
        self.assertEqual(sorted(exit_codes(tree) - documented), [])


if __name__ == "__main__":
    unittest.main()
