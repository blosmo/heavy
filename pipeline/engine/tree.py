"""Read-only views of a project tree: a folder on disk, a commit of a Git repo, or a branch on GitHub."""
import json
import subprocess
from pathlib import Path, PurePosixPath


class TreeError(Exception):
    pass


class FolderTree:
    def __init__(self, root):
        self.root = Path(root)
        self.label = str(self.root)
        if not self.root.is_dir():
            raise TreeError('not a folder: ' + str(self.root))

    def _path(self, rel):
        rel = PurePosixPath(rel)
        if rel.is_absolute() or '..' in rel.parts:
            raise TreeError('path leaves the tree: ' + str(rel))
        return self.root.joinpath(*rel.parts)

    def exists(self, rel):
        return self._path(rel).exists()

    def read(self, rel):
        try:
            return self._path(rel).read_text()
        except FileNotFoundError:
            return None

    def files(self):
        out = []
        for path in self.root.rglob('*'):
            rel = path.relative_to(self.root)
            if rel.parts and rel.parts[0] in ('.git', 'node_modules'):
                continue
            if path.is_file():
                out.append(rel.as_posix())
        return sorted(out)


class GitTree:
    def __init__(self, repo, ref):
        self.repo = str(repo)
        try:
            self.commit = self._git('rev-parse', '--verify', ref + '^{commit}').strip()
        except TreeError as error:
            raise TreeError('unknown ref ' + ref + ' in ' + self.repo + ': ' + str(error))
        self.label = self.repo + '@' + self.commit[:12]
        self._files = None

    def _git(self, *args):
        result = subprocess.run(['git', '-C', self.repo, *args], capture_output=True, text=True)
        if result.returncode != 0:
            raise TreeError(result.stderr.strip() or 'git ' + args[0] + ' failed')
        return result.stdout

    def files(self):
        if self._files is None:
            self._files = sorted(self._git('ls-tree', '-r', '--name-only', '-z', self.commit).split('\0')[:-1])
        return self._files

    def exists(self, rel):
        return listed(self.files(), rel)

    def read(self, rel):
        result = subprocess.run(['git', '-C', self.repo, 'show', self.commit + ':' + str(rel)],
                                capture_output=True, text=True)
        return result.stdout if result.returncode == 0 else None


def gh_api(*args):
    result = subprocess.run(['gh', 'api', *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise TreeError(result.stderr.strip() or 'gh api failed')
    return result.stdout


class GitHubTree:
    """A branch of a GitHub repository at its tip now, read through `gh api`: no checkout is needed."""

    def __init__(self, slug, branch):
        self.slug = slug
        self.commit = gh_api('repos/%s/commits/heads/%s' % (slug, branch), '--jq', '.sha').strip()
        self.label = slug + '@' + self.commit[:12]
        self._files = None

    def files(self):
        if self._files is None:
            data = json.loads(gh_api('repos/%s/git/trees/%s?recursive=1' % (self.slug, self.commit)))
            if data.get('truncated'):
                raise TreeError(self.label + ' has more files than one GitHub tree call returns; use a checkout')
            self._files = sorted(item['path'] for item in data['tree'] if item['type'] == 'blob')
        return self._files

    def exists(self, rel):
        return listed(self.files(), rel)

    def read(self, rel):
        if str(rel) not in self.files():
            return None
        return gh_api('-H', 'Accept: application/vnd.github.raw+json',
                      'repos/%s/contents/%s?ref=%s' % (self.slug, rel, self.commit))


def listed(names, rel):
    rel = str(rel).rstrip('/')
    return rel in names or any(name.startswith(rel + '/') for name in names)


def read_json(tree, rel):
    text = tree.read(rel)
    if text is None:
        raise TreeError(rel + ' is not in ' + tree.label)
    try:
        return json.loads(text)
    except ValueError as error:
        raise TreeError(rel + ' is not valid JSON: ' + str(error))
