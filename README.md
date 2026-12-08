<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/logo/anvil-lockup-dark-512.png">
  <source media="(prefers-color-scheme: light)" srcset="assets/logo/anvil-lockup-light-512.png">
  <img src="assets/logo/anvil-lockup-light-512.png" alt="Heavy" width="256" height="80">
</picture>

# Heavy

Heavy runs development jobs such as builds and tests on machines you control. The router picks a host
using CPU, memory and disk measurements, sends the work tree, streams the command output and copies
back the results you request. The optional queue (`ciq`) gives waiting jobs a turn by lane and age.

Heavy is v0. The config and interfaces can change. There is no support promise.

I maintain Heavy for my own work and setup. Feedback and fixes that improve Heavy in general are
welcome. I have an agent review and merge those fixes. If you use Heavy, fork it and adapt it to your
own setup. Every pipeline, set of needs and bottleneck is unique.

## Quick start

Do the three steps in order. Stop at the step that gives you what you need.

| Step | Time | You get | You need |
|---|---|---|---|
| 1. Local demos | 1 minute | gate, batch, bisect, revert and handback on a sample repository | Git, Python 3.10 or later, a POSIX shell |
| 2. One machine or a home LAN | 5 minutes | `heavy <cmd>` on your own hosts and a GitHub PR gate | SSH, rsync, `gh` |
| 3. Shared fleet | optional | one queue (`ciq`) for many callers and agents | step 2 |

### Step 1. Run the local demos (1 minute)

Start from a Heavy snapshot checkout. These demos use no SSH, no GitHub account and no queue.

```sh
sh examples/demo/run.sh
sh examples/demo/batch.sh
```

The first demo validates the sample project, plans the gate and runs its checks. Look for `gate passed` and
`batch passed`. The second demo plants a red merge, bisects it, reverts it and runs a handback hook. Look for
`hook: event=reverted` and `batch passed`. `python3 pipeline/cli.py batch --help` shows the same command for your
own repository.

### Step 2. Run jobs on one machine or a home LAN (5 minutes)

Plain LAN SSH works out of the box. Use `user@<host>.local` or `user@<LAN IP>`. Tailscale or WireGuard is optional. You
need one only when your machines are on different networks, for example a laptop that you take outside.

1. Install Git 2.40 or later, rsync 3.1 or later, the OpenSSH client and server, `/usr/bin/python3` and the
   GitHub CLI (`gh`) on this machine. Each job host needs SSH, Git, rsync 3.1 or later and `/usr/bin/python3`. On
   macOS, use Homebrew rsync.
2. Make sure that SSH to each job host needs no prompt. Heavy reaches this machine over SSH too, at `localhost`. If
   you have no key, run `ssh-keygen` and add the public key to `~/.ssh/authorized_keys` on the job host. Make sure
   that `~/.ssh/config` exists. It can be empty.
3. Link Heavy from this checkout, add your hosts and run a job. `~/.local/bin` must be on your `PATH`.

   ```sh
   heavy_src=$PWD
   mkdir -p "$HOME/.local/bin"
   ln -s "$heavy_src/router/heavy.py" "$HOME/.local/bin/heavy"
   heavy host add                       # this machine
   heavy host add mini me@mini.local    # a machine on the LAN
   cd ~/code/myapp
   heavy npm test                       # runs on the best host
   ```

`heavy host add` checks the host with one `ssh -o BatchMode=yes` call. It never accepts a host key for you. For each
check that fails (SSH without a prompt, `uname`, `/usr/bin/python3`, Git, rsync 3.1), it prints one `fix:` line and
writes nothing. When all checks pass, it writes the host to `~/.config/compute/system.json`. With no argument, it adds
this machine as `local` at `localhost`. Run the command again to check a host again: it prints `already added`. A
different address for the same name needs `--replace`. `--offers browser` marks a host for browser jobs (`pw`).

Heavy needs no other file and no environment variable. `heavy where <cmd>` prints the host that Heavy picks and runs
nothing. Each host keeps its job copies in `~/compute-router.noindex`. Heavy installs Node and the npm dependencies
on the host only for a project that names its Node version (`.node-version`, `.nvmrc` or `package.json`
`engines.node`). `heavy project add -- npm test` (below) writes `.node-version` when the project names none.

#### Gate a GitHub PR

Enroll the repository and run the gate. Do these commands in the same shell as step 2.3, in a checkout of your
repository on GitHub.

```sh
cd ~/code/myapp
heavy project add -- npm test
git add .ci/factory.json             # and .node-version, if project add wrote it
git commit -m "Add the Heavy gate"
git push
gh auth setup-git
python3 "$heavy_src/gh-tools/pr_gate.py" run
```

`heavy project add`:

- reads the repository from `git remote get-url origin` (or takes `OWNER/REPO`), and reads its numeric ID and default
  branch from `gh`. It writes the project to `projects` in `~/.config/compute/system.json`.
- writes your `gh` login to `pushers` and to `gate_publisher` when the file has none, and prints both. It never changes
  a list or a publisher that is set.
- with `-- CMD`, writes a starter `.ci/factory.json` with CMD as the one gate check, when the checkout has none. For a
  Node command it adds the install step of your lock file (`npm ci` for `package-lock.json`) and writes
  `.node-version` from your `node --version` when the project names no Node version. It writes nothing when the CI
  engine refuses the result, and prints why. Commit the new files: the gate reads `.ci/factory.json` at the tip of the
  PR's base branch.

`gh auth setup-git` lets Git fetch your private repositories with the `gh` login. `pr_gate.py run` checks the open PRs
every 60 seconds and posts the `ci-cd/gate` status. For one pass, use `pr_gate.py tick --pr N`. `pr_gate.py status N`
shows what it recorded. `systemd/cr-pr-gate.service` is an example unit for the loop.

The gate accepts public and private repositories. Each enrolled project pins `repo_id`, the numeric GitHub
repository ID. The PR base and head must belong to that repository. The PR author and the account that pushed the PR
head must both be in `pushers`. See [PR gate trust](SECURITY.md#pr-gate-trust).

For a project with a post-merge batch, set `"type": "batch"` and `batch.suites` in `.ci/factory.json`. In v0, run the
batch by hand: `python3 "$heavy_src/pipeline/cli.py" batch --repo ~/code/myapp` (see `batch --help`).

| Environment variable | Value |
|---|---|
| `PR_GATE_HEAVY` | Path to the Heavy executable. Default `~/.local/bin/heavy` in the account home. |
| `PR_GATE_GH` | GitHub CLI command or path. Default `gh`. |
| `PR_GATE_REPO` | Enrolled `owner/repo` for a manual tick. Default is the repository of the site's `deploy.origin`, else the first enrolled one. |

#### Two devices: code on one, run CI on the other

Device A is the computer where you write code. Device B is an always-on Mac mini or Linux box.

- **Device A** runs `heavy <cmd>`. Add Device B on Device A with `heavy host add deviceb me@deviceb.local`. Heavy sends
  the work tree to Device B over SSH, runs the build or test there and streams the output back.
- **Device B** runs the CI. Do step 2.3 and `heavy project add` on Device B, then run `pr_gate.py run` there. PR gates
  continue when Device A sleeps.
- When Device A's jobs and Device B's gates share Device B, add `ciq` on Device B (step 3).

### Step 3. Share the fleet between many agents (optional `ciq`)

Use the queue when more than one caller or agent sends jobs to the same hosts. `ciq` gives each waiting job a
turn by lane and age. Run it on one controller host:

```sh
mkdir -p ~/.local/share/ciq && ln -sfn "$PWD/ciq" ~/.local/share/ciq/current
python3 ~/.local/share/ciq/current/ciq.py mode order
python3 ~/.local/share/ciq/current/ciq.py serve &
sleep 2 && python3 ~/.local/share/ciq/current/ciq.py status
```

Then write `~/.config/compute/routing.json` with one key:

```json
{"version": 1, "local_fallback": false}
```

Each key that this file leaves out keeps its built-in default (`config/defaults.json`), and the never-sync lists stay
active. Heavy then admits a job on a configured host only when the queue gives the order. If `ciq` stops, jobs wait
and `heavy where` prints `ciq required by local_fallback false` with the cause. `ciq/units/ciq.service` (systemd) and
`ciq/org.example.ciq.plist` (launchd) keep the queue running.

## Factory and Time river

The Factory dashboard shows your hosts, jobs and PRs in a browser. Run it on the machine that runs the gate:

```sh
python3 "$heavy_src/dashboard/factory/server.py"
```

Open `http://127.0.0.1:43002/`. It reads the hosts of `~/.config/compute/system.json`. Tab 3, **Time river**, shows
each finished job on a time line: its host, start, end and result. It reads them from
`~/.local/share/compute-router/jobs.log`, where `heavy` writes one line for each job.

## Tests

Run this from the checkout root with Python 3.10 or later. The script uses sample config and a
disposable site file for multi-host tests.

```sh
sh tests/run.sh
```

Install Node.js 22 or later to run the watcher tests. The script skips them when Node.js is absent.

## What it needs

Install SSH, Git, rsync 3.1 or later and `/usr/bin/python3` on the caller and each job host. On macOS,
install Homebrew rsync. Heavy checks `/opt/homebrew/bin/rsync` before `/usr/bin/rsync` on the caller.
SSH must find Homebrew rsync on each macOS job host. The GitHub gate needs a repository and the
`gh` CLI. Heavy manages Node.js for projects with
`.node-version`, `.nvmrc`, `package.json` `engines.node`, or a project config that sets `node`.
On a cache miss, the runner downloads Node from `nodejs.org` with `curl`. Set
`install.node_cache_only: true` in routing config to require a preloaded runtime.
Shell-only projects need SSH and the job's own commands. The queue, dashboards,
provider and notifier adapters are optional.
[tests/test_core_boundary.py](tests/test_core_boundary.py) checks this dependency boundary.

## Architecture

```mermaid
flowchart LR
    Project["Project CI config"] --> Pipeline["Pipeline: validate, plan gate and batch"]
    Pipeline --> Caller["Caller runs planned commands"]
    Caller --> Router["Heavy router"]
    Router <-->|"admission and host samples"| Queue["Optional queue (ciq)"]
    Router -->|"SSH: send work and run"| Fleet["Your job hosts"]
    Router -->|"overflow"| Providers["Optional providers"]
    Fleet -->|"host samples"| Dashboard["Machines dashboard"]
```

- [Router](router/) probes hosts, chooses a job host and streams output from the remote runner.
- [Queue](ciq/) tracks waiting jobs, lane order and host holds.
- [Pipeline](pipeline/) validates a project config and produces dry plans. See the [config schema](pipeline/engine/schema/factory.v2.schema.json).
- [Dashboard](dashboard/machines/) shows CPU, memory, network and disk use.
- Optional providers offer overflow capacity. Setup depends on the provider.

## Configuration

The config of a fleet is in `~/.config/compute/` below the passwd home:

- `system.json`: the one settings file of the fleet. `heavy host add` and `heavy project add` write it: the job hosts
  (`hosts`), the enrolled projects (`projects`: repository, repository ID, branch), the accounts the gate serves
  (`pushers`) and the login that posts `ci-cd/gate` (`gate_publisher`). A larger fleet also sets the primary host (it
  deploys), the plugs and the hosts that receive a release from `deploy.py --hosts` (`deploy: true`). Schema:
  `config/system.schema.json`. Template with four hosts: `config/system.example.json`.
- `routing.json` (optional): lanes, admission thresholds, cleanup caps and provider settings. Each key that it leaves
  out takes its built-in default (`config/defaults.json`, else the default in the code). Template:
  `config/routing.example.json`.
- `site.json` (optional): the site values. Without it, Heavy uses the neutral values of `config/site.example.json`
  with the keys of the system file. `tests/test_site_config.py` checks that a site file and the template have the
  same keys.
- The pre-merge gate has no file of its own. Each repository's `.ci/factory.json` gives its gate checks.
- `ciq/deploy.conf`: the repository and branch that the queue deploy script accepts. Template: `ciq/deploy.conf.example`.

A routing or site file reads the `system.json` in its own folder. Heavy reads the routing file in this order: the
installed `~/.config/compute/routing.json` (or the `system.json` there alone), `COMPUTE_ROUTING_CONFIG`, then
`config/routing.json` of the checkout. Where a file is installed, Heavy ignores the variable. The site file comes from
`COMPUTE_SITE_CONFIG`, then `config/site.json` of the checkout, then `~/.config/compute/site.json`.

Alerts and the agent system (both optional):

- Alerts (`router/mini_watch.py`; host down, drive and Docker incidents, a stalled watcher) go through
  `router/notify.py`: `send(channel, text, target)` with the channels `event` and `direct`. Pick the adapter in
  `site.json` `notify.adapter` (`stdout`, `webhook` with `url`, `argv` with a command template that uses `{channel}`,
  `{target}` and `{text}`, or the name of your own module with `send()` and `check_target()`); `routing.json`
  `mini_alerts.notify` holds its settings and `mini_alerts.topic` the target. `notify.target_pattern` fixes the form of
  a target. The watcher's form is `watcher/notify.mjs`.
- An agent system that runs the jobs plugs in through `site.json` `agent_hooks.module` (`router/agent_hooks.py`: the
  task of a job folder and when its work landed, the files its processes hold open) and `agent_env` (its environment
  variable names). Without them the router works the same, with less evidence for failed-output cleanup.
- The pre-merge gate uses the gh login and Git credentials of `site.json` `paths.gate_home` (default: the passwd
  home). `gate_publisher` in `system.json` must be that login: `deploy.py` and the merge batch count only the
  `ci-cd/gate` statuses that it posted.

Files of the caller:

- `~/.cache/heavy/` (below the passwd home, whatever `$HOME` is): probe, gate and busy caches, copy-in slot locks and
  queue markers that all `heavy` processes of the user share. `heavy` makes it with mode 0700 and refuses to use it
  when it is a link or belongs to another user. `HEAVY_STATE_DIR` names another folder (an absolute path).
- `~/.local/share/compute-router/`: job log, proof records (`-e` names and a digest, not the values) and staging.
- An environment path (for example `E2E_REPORT_DIR=/abs/path`) outside the work tree is given to the job as a scratch
  folder on the host. It is copied back only when it is below the folder where `heavy` was started, the caller's
  `$TMPDIR` (only when it is a real folder of this user that no group or other user can write), the heavy output
  folder `~/.local/share/compute-router/output/` (`HEAVY_OUTPUT_DIR` names another one), or a folder in
  `sync.env_output_roots` (absolute paths, default none).
- A snapshot folder without `.git` can be seeded from the Git objects of the work tree it was made from:
  `heavy seed-marker DIR --worktree WT [--commit SHA]` writes `DIR/.heavy-seed.json`. Only markers that `heavy`
  wrote for that folder are used; others give a full copy of the folder.

### Outside runners (optional)

`heavy` can send a job to an outside runner (a machine that it does not own, lent for one job) when every eligible
host is at its capacity line and the queue gives the go. It reaches an outside runner only through a plug: a
service of another project that serves one Unix socket on the same host. See
[router/outside.py](router/outside.py) and its contract cases
[tests/fixtures/outside-cases.json](tests/fixtures/outside-cases.json). heavy's config names no plug. With no plug socket, and also with
a slow, wrong or resting plug, jobs run on your own hosts only. heavy takes only free offers unless
`outside_runners.allow_paid` is true in the site file.

## Security

`heavy` runs commands that its caller gives it on your hosts. Read [SECURITY.md](SECURITY.md) before you give
anybody access.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
