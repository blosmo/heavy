"""The enrolled projects: a project's row in the site file plus its own .ci/factory.json.

The row (router/site_config.py `enrolled`) holds what the site knows: the GitHub slug, the branch, the controller
checkout and the state folder. The file holds everything the project decides. `load` reads the file at
origin/<branch> of the checkout.
"""
from dataclasses import dataclass, field
import importlib.util
from pathlib import Path
import subprocess
import sys

from . import config
from .tree import GitTree, TreeError

SITE_CONFIG = Path(__file__).resolve().parents[2] / 'router' / 'site_config.py'


class ProjectError(ValueError):
    """A project that is not enrolled, or whose file is refused. `problems` is the list config.validate gives."""

    def __init__(self, name, problems):
        self.name, self.problems = name, problems
        super().__init__('project %s: %s' % (name, '; '.join(
            '%s %s: %s' % (p['code'], p['at'], p['message']) for p in problems)))


@dataclass(frozen=True)
class Project:
    name: str
    github: str
    repo_id: int
    branch: str
    checkout: str
    state: str
    gate: str
    resources: dict
    cfg: dict
    type: str = 'batch'
    gate_branches: list = field(default_factory=list)   # the other branches the PR gate serves
    handback: dict = None
    verified: str = None


def site_config():
    spec = importlib.util.spec_from_file_location('ci_pipeline_site_config', SITE_CONFIG)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def names(site=None):
    return sorted(site_config().enrolled(data=site))


def read(name, branch, tree):
    """The project file of `tree`, valid for the enrollment (name, branch). name None: the file names the project."""
    cfg, problems = config.validate(tree, name, branch=branch)
    if not problems and cfg['repo']['branch'] != branch:
        problems = [config.problem('E-PROJECT', '/repo/branch',
                                   'is "%s", the enrollment branch is "%s"' % (cfg['repo']['branch'], branch))]
    if problems:
        raise ProjectError(name or tree.label, problems)
    return cfg


def load(name, site=None, fetch=False):
    """fetch: update the checkout's origin branches first, so the file is the one GitHub has now."""
    rows = site_config().enrolled(data=site)
    if name not in rows:
        raise ProjectError(name, [config.problem('E-PROJECT', '/project', 'is not enrolled in the site file (enrolled: %s)'
                                                 % (', '.join(sorted(rows)) or 'none'))])
    row = rows[name]
    if fetch:
        subprocess.check_output(['git', '-C', row['checkout'], 'fetch', '--quiet', '--prune', 'origin',
                                 '+refs/heads/*:refs/remotes/origin/*'], text=True, timeout=120)
    try:
        tree = GitTree(row['checkout'], 'origin/' + row['branch'])
    except TreeError as error:
        raise ProjectError(name, [config.problem('E-TREE', '/', str(error))])
    cfg = read(name, row['branch'], tree)
    if 'type' not in cfg:
        print('type-source=site project=%s type=%s' % (name, row['type']), file=sys.stderr)
    return Project(name=name, cfg=cfg, **dict(row, type=cfg.get('type', row['type'])))
