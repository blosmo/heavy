"""deploy.py's steps for plugs: which plugs the site file registers for this
host, their units and drop-ins, a restart only when a plug's files changed and it runs nothing, and the retirement
lists of the plugs. Every plug is handled the same way; no plug is named here.

All talk with a running plug goes through the release's router/outside.py."""
import hashlib
import importlib.util
import json
import os
import subprocess
import shutil
import time
import uuid
from pathlib import Path

DROPIN = '20-router-release.conf'
MARK = '# heavy plug '
CURRENT = '%h/.local/share/compute-router-repo/current/'
DRAIN_S = 600.0
HEALTH_S = 10.0


class PlugError(Exception):
    pass


def client(release):
    spec = importlib.util.spec_from_file_location('deploy_outside', release / 'router/outside.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(release):
    """The plugs of this host in the release, or raises PlugError. A release from before plugs/ has none."""
    release = Path(release)
    return registered(release, client(release)) if (release / 'plugs').is_dir() else []


def settings(release, path):
    """A settings file of the release with the keys of the system file beside it, through the release's own
    router/system_config.py (a release from before it has full settings files)."""
    data = json.loads(path.read_text())
    module = release / 'router/system_config.py'
    if not module.is_file():
        return data
    spec = importlib.util.spec_from_file_location('deploy_release_system_config', module)
    system = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(system)
    return (system.routing if path.name.startswith('routing') else system.site)(data, str(path))


def registered(release, outside):
    """The plugs that the release's site file, with its system file, registers for this host, sorted (a release
    with only the templates registers what they do: nothing). Refuses a name that cannot be a folder, a host list that
    is not a list of the hosts of routing.json callers.hosts, and a name with no folder or no unit in the release."""
    site_file = next((path for path in (release / 'config/site.json', release / 'config/site.example.json')
                      if path.is_file()), None)
    try:
        site = settings(release, site_file) if site_file else {}
        table = (site.get('outside_runners') or {}).get('plugs', {})
        if not isinstance(table, dict):
            raise PlugError('plugs: outside_runners.plugs must be an object of name: [hosts]')
        if not table:
            return []
        hosts = set((settings(release, release / 'config/routing.json').get('callers') or {}).get('hosts') or {})
    except (OSError, ValueError) as error:
        raise PlugError('plugs: the site or routing file of the release cannot be read: %s' % error)
    here = outside.this_host(str(site_file))
    names = []
    for name, listed in sorted(table.items()):
        if not outside.NAME.fullmatch(name):
            raise PlugError('plug %r: a name is a lower-case letter, then at most 30 letters, digits or -' % name)
        if not isinstance(listed, list) or not listed or set(map(str, listed)) - hosts or not all(
                isinstance(one, str) for one in listed):
            raise PlugError('plug %s: its hosts must be a list of the hosts of routing.json callers.hosts (%s)'
                            % (name, ', '.join(sorted(hosts))))
        folder = release / 'plugs' / name
        if folder.is_symlink() or not folder.is_dir():
            raise PlugError('plug %s: the release has no folder plugs/%s/' % (name, name))
        if not unit_file(release, name).is_file():
            raise PlugError('plug %s: the release has no plugs/%s/units/%s-plug.service' % (name, name, name))
        if here in listed:
            names.append(name)
    return names


def unit_file(release, name):
    return release / 'plugs' / name / 'units' / (name + '-plug.service')


def digest(release, name):
    """The hash of what a running plug loads: its folder without tests and caches, the router files that its
    `imports` file lists, and the release's config/system.json (a plug takes its limits there)."""
    folder = release / 'plugs' / name
    files = [path for path in folder.rglob('*') if path.is_file() and not path.is_symlink()
             and not {'tests', '__pycache__'} & set(path.relative_to(folder).parts) and path.suffix != '.pyc']
    listed = folder / 'imports'
    for line in listed.read_text().split() if listed.is_file() else ():
        if line.startswith('/') or '..' in line.split('/') or not (release / line).is_file():
            raise PlugError('plug %s: imports names %r, which is not a file of the release' % (name, line))
        files.append(release / line)
    system = release / 'config/system.json'
    if system.is_file():
        files.append(system)
    found = hashlib.sha256()
    for path in sorted(files):
        found.update(('%s\0%s\n' % (path.relative_to(release), hashlib.sha256(path.read_bytes()).hexdigest())).encode())
    return found.hexdigest()


def dropin_text(release, name):
    """The drop-in of the plug's unit for this release: the [Unit] and [Service] settings of the release's unit
    file with the release path in place of `current`. An installed unit file of an older install keeps its place
    as the rollback target; these settings override it."""
    if any(char.isspace() for char in str(release)):
        raise PlugError('plugs: the release path has white space: %s' % release)
    pinned = str(release).replace('%', '%%') + '/'
    lines, section, started = [MARK + '%s %s' % (name, digest(release, name))], None, False
    for line in unit_file(release, name).read_text().splitlines():
        text = line.strip()
        if text.startswith('['):
            section = text
            if section in ('[Unit]', '[Service]'):
                lines.append(section)
        elif section not in ('[Unit]', '[Service]') or not text or text.startswith('#') or text.startswith('Description='):
            continue
        elif text.startswith('ExecStart='):
            if CURRENT + 'plugs/%s/' % name not in text:
                raise PlugError('plug %s: ExecStart of its unit must name its code below %splugs/%s/' % (name, CURRENT, name))
            lines += ['ExecStart=', text.replace(CURRENT, pinned)]
            started = True
        else:
            lines.append(text)
    if not started:
        raise PlugError('plug %s: its unit has no ExecStart' % name)
    return '\n'.join(lines) + '\n'


def marked(text):
    """(name, digest) of a drop-in that this step wrote, or None."""
    first = (text or '').split('\n', 1)[0]
    words = first[len(MARK):].split() if first.startswith(MARK) else []
    return tuple(words) if len(words) == 2 else None


def systemctl(*args, check=True):
    return subprocess.run(['systemctl', '--user', *args], check=check, timeout=900)


def running_release(unit, name):
    """The release folder that the unit's main process runs from, read from its command line; None when the unit
    does not run or runs code from somewhere else (an older install)."""
    shown = subprocess.run(['systemctl', '--user', 'show', '-p', 'MainPID', '--value', unit], capture_output=True,
                           text=True, timeout=30)
    pid = shown.stdout.strip()
    if shown.returncode or not pid.isdigit() or pid == '0':
        return None
    try:
        words = Path('/proc/%s/cmdline' % pid).read_bytes().split(b'\0')
    except OSError:
        return None
    folder = '/plugs/%s/' % name
    return next((Path(word.split(folder)[0]) for word in map(os.fsdecode, words) if folder in word), None)


def write(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix('.new')
    temp.write_text(text)
    os.replace(temp, path)


class Step:
    """One run of the plug step: release (the release folder), base (the folder of `current`), units (the systemd
    user unit folder), trash (the Trash folder). Each decision comes from what is on the host now (the unit, the
    drop-in, the release that the plug runs from), so a run after a run that stopped half-way finishes its work.
    ctl, running and sleep are injected so that the tests use no systemd."""

    def __init__(self, release, base, units, trash, outside=None, ctl=systemctl, running=running_release,
                 sleep=time.sleep, out=print):
        self.release, self.base, self.units, self.trash_dir = Path(release), Path(base), Path(units), Path(trash)
        self.running = running
        self.outside = outside or client(self.release if (self.release / 'plugs').is_dir()
                                         else Path(__file__).resolve().parents[1])
        self.ctl, self.sleep, self.out = ctl, sleep, out

    def trash(self, path):
        if os.path.lexists(path):
            self.trash_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.move(str(path), str(self.trash_dir / ('%s-%s' % (path.name, uuid.uuid4().hex))))

    def ask(self, name, op, *args):
        """One request to the plug's socket through the release's client; None when no plug answers."""
        try:
            found = self.outside.plugs(None, [name])
            return op(found[0], *args) if found else None
        except self.outside.PlugError:
            return None

    def busy(self, name):
        """The runs in flight; 0 when no plug answers (nothing to cut)."""
        return (self.ask(name, self.outside.status) or {}).get('busy', 0)

    def drain_look(self, name):
        """busy, as the reply of a drain for DRAIN_S; status for a plug that does not know drain."""
        busy = self.ask(name, self.outside.drain, DRAIN_S)
        return self.busy(name) if busy is None else busy

    def healthy(self, name):
        deadline = time.monotonic() + HEALTH_S
        while time.monotonic() < deadline:
            if getattr(self.ask(name, self.outside.hello), 'health', None) == 'ok':
                return True
            self.sleep(0.2)
        return False

    def drained(self, name):
        """True when the plug runs nothing: at once, or after a wait of at most DRAIN_S. Each look at busy is a
        drain, also of a plug that restarted meanwhile, so no start lands between the last look and the restart."""
        deadline = time.monotonic() + DRAIN_S
        busy = self.drain_look(name)
        while busy and time.monotonic() < deadline:
            self.sleep(2.0)
            busy = self.drain_look(name)
        if busy:
            self.ask(name, self.outside.drain, 0)
            self.out('plug %s: restart pending (busy %d)' % (name, busy))
        return not busy

    def install(self, name):
        unit = name + '-plug.service'
        for source in sorted((self.release / 'plugs' / name / 'units').glob('*.service')):
            link = self.units / source.name
            if not os.path.lexists(link):
                self.units.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.symlink(self.base / 'current' / source.relative_to(self.release), link)
                self.ctl('daemon-reload')
                self.ctl('enable', source.name)
        dropin = self.units / (unit + '.d') / DROPIN
        previous = dropin.read_text() if dropin.is_file() else None
        candidate = dropin_text(self.release, name)
        if candidate != previous:
            write(dropin, candidate)
            self.ctl('daemon-reload')
        if self.runs_these_files(unit, name) or not self.drained(name):
            return
        self.ctl('restart', unit)
        if self.healthy(name):
            self.out('plug %s: restarted on %s' % (name, self.release.name))
            return
        if previous is None:
            os.replace(dropin, dropin.with_suffix('.failed'))
        else:
            write(dropin, previous)
        self.ctl('daemon-reload')
        self.ctl('restart', unit, check=False)
        raise PlugError('plug %s: hello did not give health ok within %d s after the restart; the old drop-in is back'
                        % (name, HEALTH_S))

    def runs_these_files(self, unit, name):
        """True when the plug runs from a release whose plug files are those of this release: no restart needed."""
        folder = self.running(unit, name)
        try:
            return folder is not None and digest(folder, name) == digest(self.release, name)
        except (PlugError, OSError):
            return False

    def remove(self, name):
        """A plug that left the registration line. A unit that this step linked is stopped, disabled and moved to
        the Trash. A unit file of an older install stays and runs again without the drop-in (the rollback rule)."""
        unit = name + '-plug.service'
        dropin = self.units / (unit + '.d') / DROPIN
        link = self.units / unit
        if link.is_symlink():
            self.ctl('disable', '--now', unit, check=False)
            for path in (link, dropin):
                self.trash(path)
            self.ctl('daemon-reload')
            self.out('plug %s: stopped and removed' % name)
            return
        if self.drained(name):
            os.replace(dropin, dropin.with_suffix('.disabled'))
            self.ctl('daemon-reload')
            self.ctl('restart', unit, check=False)
            self.out('plug %s: the release has no such plug; its installed unit runs again' % name)

    def run(self):
        names = registered(self.release, self.outside) if (self.release / 'plugs').is_dir() else []
        for name in names:
            self.install(name)
        for dropin in sorted(self.units.glob('*-plug.service.d/' + DROPIN)):
            owner = marked(dropin.read_text())
            if owner and owner[0] not in names:
                self.remove(owner[0])
        for link in sorted(self.units.glob('*-plug.service')):
            name = link.name[:-len('-plug.service')]
            # a unit that this step linked for a release that failed its health check has no drop-in
            if name not in names and link.is_symlink() and os.readlink(link) == str(unit_file(self.base / 'current', name)):
                self.remove(name)
        return names


def retirement_entries(tree, notes, sections):
    """(the bytes that the release hash covers, the set of retired paths): the list of the notes file and the
    retired.json of every plug. A path names a file of a deploy section, with no glob. Raises ValueError."""
    tree = Path(tree)
    raw, entries = b'', set()
    for path in [tree / notes] + sorted(tree.glob('plugs/*/retired.json')):
        if not os.path.lexists(path):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError('retirement manifest must be a regular file')
        data = path.read_bytes()
        try:
            paths = json.loads(data)
        except ValueError as error:
            raise ValueError('invalid retirement manifest: %s' % error) from error
        if not isinstance(paths, list):
            raise ValueError('retirement manifest must be a list of paths')
        if paths or path == tree / notes:
            raw += data
        for rel in paths:
            if not isinstance(rel, str):
                raise ValueError('retirement manifest path must be a string')
            parts = rel.split('/')
            if (len(parts) < 2 or parts[0] not in sections or any(p in ('', '.', '..') for p in parts)
                    or any(c in '*?[]\\' or ord(c) < 32 or ord(c) == 127 for c in rel) or rel in entries):
                raise ValueError('invalid or duplicate retirement path: ' + repr(rel))
            entries.add(rel)
    return raw, entries
