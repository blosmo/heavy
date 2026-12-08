"""Which repository files a test imports or reads: the paths its own text names.

The PR gate runs each test that names a changed path. One PR changed config/routing.json, which the unchanged
tests/test_gate_workers.py reads, and another changed watcher/goal_alerts.py, which the unchanged
watcher/test_throughput.py imports. The gate ran neither test; the deploy suite found both failures after the merge.
Only the test's own names count: router modules import each other, so following them would select most tests for
most PRs. The full suite after the merge covers what a test reaches through other modules.

The scan is textual and errs toward more files:
- Python: `import a.b` and `from a import b` name every file whose path ends in a.py, a/b.py, a/__init__.py or
  a/b/__init__.py; relative imports resolve from the test's folder. Node: relative `import`, `import()` and
  `require()` paths.
- Each string literal, and each run of up to RUN adjacent literals joined only by `,` or `/` (os.path.join,
  path.join, pathlib, a list of paths), names a file from the test's folder and from the repository root; a run
  that ends the literals can also name a folder. A named folder names every file under it; for a Python test only the folder's
  non-Python files, because a Python folder literal is mostly a sys.path entry whose modules the imports name.
- In a Python test, a word such as routing.json or lock.sh names a file in the same folder.
"""
import ast
import posixpath
import re

LITERAL = re.compile(r'''(['"])((?:(?!\1)[^\\\n])*)\1''')
SEPARATOR = re.compile(r'\s*[,/]\s*\Z')
IMPORT = re.compile(r'''(?:\bfrom|\bimport\s*\(|\bimport|\brequire\s*\()\s*(['"])(\.{1,2}(?:/[^'"\n]*)?)\1''')
NODE_EXTENSIONS = ('.js', '.mjs', '.cjs', '.json')
NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]*\.(?:mjs|cjs|js|sh|py|json)\b')
RUN = 6


def literal_runs(text):
    """Consecutive string literals separated only by commas or slashes."""
    runs, run, end = [], [], None
    for match in LITERAL.finditer(text):
        if run and SEPARATOR.match(text[end:match.start()]):
            run.append(match.group(2))
        else:
            if run:
                runs.append(run)
            run = [match.group(2)]
        end = match.end()
    if run:
        runs.append(run)
    return runs


def node_candidates(path):
    """The files Node resolves a relative specifier to, in its order: the exact path, the path with an extension,
    then the folder's index file. Every Node specifier goes through here."""
    path = posixpath.normpath(path)
    suffixed = () if path.endswith('.') else tuple(path + ext for ext in NODE_EXTENSIONS)
    return [path, *suffixed,
            *(posixpath.join(path, 'index' + ext) for ext in NODE_EXTENSIONS)]


def dotted(name):
    """a.b.c imports a, a.b and a.b.c."""
    parts = name.split('.')
    return ['.'.join(parts[:end]) for end in range(1, len(parts) + 1)]


def python_imports(path, text):
    """Dotted module names that a Python file imports; a relative import is `/` and its dotted path from the root."""
    try:
        tree = ast.parse(text)
    except Exception:       # SyntaxError, and RecursionError or MemoryError for deep nesting in a PR's file
        return
    folder = posixpath.dirname(path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield from dotted(alias.name)
        elif isinstance(node, ast.ImportFrom):
            names = [((node.module + '.') if node.module else '') + alias.name for alias in node.names]
            if node.module:
                names.append(node.module)
            if node.level:
                base = folder
                for _ in range(node.level - 1):
                    base = posixpath.dirname(base)
                prefix = (base.replace('/', '.') + '.') if base else ''
                yield from ('/' + prefix + name for name in names)
                if base:
                    yield '/' + base.replace('/', '.')
            else:
                for name in names:
                    yield from dotted(name)


class Index:
    """The files of one tree, their folders and their Python module names."""

    def __init__(self, files):
        self.files = frozenset(files)
        self.folders = {}
        self.modules = {}
        for path in self.files:
            folder = posixpath.dirname(path)
            while folder:
                self.folders.setdefault(folder, set()).add(path)
                folder = posixpath.dirname(folder)
            if path.endswith('.py'):
                parts = path[:-3].split('/')
                if parts[-1] == '__init__':
                    parts.pop()
                for start in range(len(parts)):
                    self.modules.setdefault('.'.join(parts[start:]), set()).add(path)
                self.modules.setdefault('/' + '.'.join(parts), set()).add(path)

    def named(self, test, text):
        """The test itself and the files that its text imports or names."""
        out = {test}
        folder = posixpath.dirname(test)
        ancestors = set()
        up = folder
        while up:
            ancestors.add(up)
            up = posixpath.dirname(up)
        python = test.endswith('.py')
        names, folders = [], []
        if python:
            for module in python_imports(test, text):
                out |= self.modules.get(module, set())
            names.extend(posixpath.join(folder, name) for name in NAME.findall(text))
        for match in IMPORT.finditer(text):
            names.extend(node_candidates(posixpath.join(folder, match.group(2))))
        for run in literal_runs(text):
            for start in range(len(run)):
                for end in range(start + 1, min(len(run), start + RUN) + 1):
                    parts = run[start:end]
                    if all(part in ('', '.', '..') for part in parts) or any('\0' in part for part in parts):
                        continue
                    both = (posixpath.join(folder, *parts), posixpath.join(*parts))
                    names.extend(both)
                    if end == len(run):
                        folders.extend(both)
        for candidate in names:
            name = posixpath.normpath(candidate)
            if name in self.files and name not in ancestors:
                out.add(name)
        for candidate in folders:
            name = posixpath.normpath(candidate)
            if name.startswith(('../', '/')) or name in ('.', '..') or name in ancestors:
                continue
            if name in self.folders:
                out |= {one for one in self.folders[name] if not (python and one.endswith('.py'))}
        return out


def affected(tests, changed, read, files):
    """The tests among `tests` that name a path in `changed`. read(test) returns its text or None."""
    changed = set(changed)
    index = Index(set(files) | changed)
    return [test for test in tests if index.named(test, read(test) or '') & changed]
