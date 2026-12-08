"""A throwaway host for deploy.py tests: HOME, BASE and the live folders in a temp folder, the real deploy.py code,
and only the outside world replaced (git archive, the merge batch status, GitHub main, the host tool versions)."""
import contextlib
import importlib.util
import io
import os
import re
import shutil
import tempfile
import types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
OLD, NEW = 'a' * 40, 'b' * 40
OLD_FILES = {'router/a.py': 'A = "old"\n', 'router/b.py': 'B = 1\n', 'config/c.json': '{"v": 1}\n',
             'pipeline/p.py': 'P = 1\n', 'tests/run.sh': 'true\n'}
NEW_FILES = {'router/a.py': 'A = "new"\n', 'router/n.py': 'N = 1\n', 'config/c.json': '{"v": 1}\n',
             'pipeline/p.py': 'P = 1\n', 'tests/run.sh': 'true\n', 'notes/deploy-retirements.json': '["router/b.py"]\n'}
ARGS = types.SimpleNamespace(baseline=None, dry_run=False, commit='HEAD')


def load_deploy(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'deploy.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_tree(tree, files):
    for rel, text in files.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text)
    return tree


class Host:
    """home, base, live folders and units of the sandbox; trees maps a commit to its source tree."""

    def __init__(self, deploy, root, trees):
        self.deploy, self.root, self.trees = deploy, root, trees
        self.home = root / 'home'
        self.base = self.home / deploy.BASE_REL
        self.units = self.home / '.config/systemd/user'
        self.live = {'router': self.home / '.local/share/compute-router', 'config': self.home / '.config/compute',
                     'pipeline': self.home / '.local/share/ci-pipeline'}

    def enroll(self, commit=OLD):
        for rel, text in self.trees[commit].items():
            if rel.split('/')[0] in ('router', 'config'):
                write_tree(self.home, {str(self.deploy.live_path(rel).relative_to(self.home)): text})
        with contextlib.redirect_stdout(io.StringIO()):
            self.deploy.enroll(commit, False)

    def run(self, call, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return call(*args)

    def state(self):
        """'OLD-OK' / 'NEW-OK' when current is that release, every managed live path is its enrolled link with its
        bytes and no managed path of the other release is left; else what is wrong."""
        deploy = self.deploy
        current = deploy.current_commit()
        if current not in (OLD, NEW):
            return 'current is %s' % current
        release = self.base / 'releases' / current
        other = self.base / 'releases' / (NEW if current == OLD else OLD)
        try:
            deploy.verify_anchors(release, runtime_links=deploy.release_links())
            deploy.verify_live(release, runtime_links=deploy.release_links())
        except (deploy.DeployError, OSError) as error:
            return 'current %s: %s' % (current[:3], str(error).replace(str(self.home), '~'))
        mine = set(deploy.manifest(release, deploy.release_links()))
        if other.is_dir():
            for rel in sorted(set(deploy.manifest(other, deploy.release_links())) - mine):
                if os.path.lexists(deploy.live_path(rel)):
                    return 'current %s: stray %s' % (current[:3], rel)
        return ('OLD' if current == OLD else 'NEW') + '-OK'


@contextlib.contextmanager
def host(deploy, trees=None):
    trees = trees or {OLD: OLD_FILES, NEW: NEW_FILES}
    with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
        root = Path(folder).resolve()
        box = Host(deploy, root, trees)
        box.base.mkdir(parents=True)
        sources = {commit: write_tree(root / ('src-' + commit[:4]), files) for commit, files in trees.items()}
        for name, value in (('BASE', box.base), ('HOME', box.home), ('SECTIONS', box.live),
                            ('TRASH', box.home / '.local/share/Trash/files'),
                            ('CIQ_CURRENT', box.home / 'no-ciq/current/ciq.py'),
                            ('archive', lambda commit, dest: shutil.copytree(sources[commit], dest)),
                            ('verify_green_main', lambda commit, context: None),
                            ('verify_live_base', lambda live, new: None),
                            ('refresh_agent_shims', lambda release: None), ('old_tools', lambda: [])):
            stack.enter_context(mock.patch.object(deploy, name, value))
        stack.enter_context(mock.patch.dict(os.environ, {'TMPDIR': str(root)}))
        yield box


class FakeOutside:
    """The plug client that plugs/install.py Step talks to: every named plug is registered for this host, runs
    nothing, and answers hello with health ok unless its name is in `sick`."""
    NAME = re.compile(r'[a-z][a-z0-9-]{0,30}')
    PlugError = type('PlugError', (Exception,), {})
    sick = ()

    @staticmethod
    def this_host(site_file=None):
        return 'h'

    @staticmethod
    def plugs(folder, names):
        return list(names)

    @staticmethod
    def status(plug):
        return {'busy': 0}

    @classmethod
    def hello(cls, plug):
        return types.SimpleNamespace(health='down' if plug in cls.sick else 'ok')

    @staticmethod
    def drain(plug, for_s):
        return 0


def plug_files(*names):
    """The release files that register the named plugs for host h."""
    files = {'config/site.json': '{"outside_runners": {"plugs": {%s}}}' % ', '.join('"%s": ["h"]' % n for n in names),
             'config/routing.json': '{"callers": {"hosts": {"h": {}}}}'}
    for name in names:
        files['plugs/%s/run.py' % name] = '# plug %s\n' % name
        files['plugs/%s/units/%s-plug.service' % (name, name)] = (
            '[Unit]\nDescription=x\n[Service]\nExecStart=/usr/bin/python3 %%h/.local/share/compute-router-repo/current/'
            'plugs/%s/run.py\n' % name)
    return files
