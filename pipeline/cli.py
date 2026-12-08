#!/usr/bin/python3
"""ci: the shared CI engine: config, validation, dry plans and the land kit's batch verdict.

usage:
  cli.py validate (--tree DIR | --repo REPO [--ref REF]) [--project P] [--file FILE] [--json]
  cli.py validate-config (--tree DIR | --repo REPO [--ref REF]) [--project P] [--file FILE] [--json]
  cli.py plan gate|batch (--tree DIR | --repo REPO [--ref REF]) [--changed PATH ...]
  cli.py verdict --project P --parts DIR --plan FILE --jobs FILE --record FILE [--retried N,..] [--repo DIR]
                 [--github-output FILE]   the engine's batch verdict instead of the kit's
  cli.py enroll OWNER/REPO [--site FILE] [--project P] [--branch B] [--repo-id N] [--tree DIR] [--checkout PATH]
                [--own-gate] [--replace]   write the project's row into the site file
  cli.py batch [--repo DIR] [--branch B] [--last-green SHA] [--state-file FILE] [--runner local|heavy]
              [--apply-revert [--push]] [--hook-cmd CMD | --hook-url URL | --notify-adapter NAME]
              the post-merge batch of a branch: bisect, revert and a handback on red (recover.py)
  cli.py rules                      the fixed engine rules
  cli.py explain NAME               what a problem code (E-BUDGET) or a config key (gate.checks.seconds) means

exit codes: 0 ok, 1 error, 2 config invalid (`batch`: 3 red)
No command has an effect on a project (no push, no revert, no deploy, no message), except `verdict`: it rewrites
the kit's verdict record and step outputs, which the kit then publishes. `enroll` writes one row of the site file.
`batch` sends its handback, and with --apply-revert lands a tested revert on the branch (--push: on the remote).
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

from engine import config, plans, projects, rules  # noqa: E402
from engine.tree import FolderTree, GitHubTree, GitTree, TreeError, gh_api  # noqa: E402


def tree_of(args):
    if getattr(args, 'tree', None):
        return FolderTree(args.tree)
    if getattr(args, 'repo', None):
        return GitTree(args.repo, args.ref or 'HEAD')
    raise TreeError('name --tree DIR or --repo REPO')


def print_problems(problems, stream=sys.stdout):
    for p in problems:
        print('%s %s: %s' % (p['code'], p['at'], p['message']), file=stream)


def cmd_validate(args):
    tree = tree_of(args)
    text = Path(args.file).read_text() if args.file else None
    cfg, problems = config.validate(tree, args.project, text=text)
    if args.json:
        print(json.dumps({'tree': tree.label, 'valid': not problems, 'problems': problems}, indent=2))
    elif problems:
        print('invalid: ' + tree.label)
        print_problems(problems)
    else:
        gate = plans.gate(cfg)
        print('valid: %s (%s); gate plan %d/%d s worst case, %d steps; batch %d suite(s)' % (
            tree.label, cfg['project'], gate['seconds'], gate['budgetSeconds'], len(gate['steps']),
            len(cfg['batch']['suites'])))
    return 0 if not problems else args.invalid_exit


def cmd_plan(args):
    tree = tree_of(args)
    text = Path(args.file).read_text() if args.file else None
    cfg, problems = config.validate(tree, text=text)
    if problems:
        print_problems(problems, sys.stderr)
        return 2
    if args.stage == 'gate':
        changed = args.changed if args.changed else None
        plan = plans.gate(cfg, changed)
    else:
        plan = plans.batch(cfg)
    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


def cmd_verdict(args):
    try:
        from adapters.kit_verdict import live_verdict
        plan = json.loads(Path(args.plan).read_text()) if args.plan and Path(args.plan).is_file() else {}
        jobs = json.loads(Path(args.jobs).read_text()) if args.jobs and Path(args.jobs).is_file() else []
        side = live_verdict(args.project, args.parts, plan, jobs, args.record, repo=args.repo,
                            github_output=args.github_output)
    except Exception as error:  # the batch must not fail because of the engine; the kit's verdict stands
        print('ENGINE VERDICT FAILED (live mode): %s: %s; the kit verdict stands' % (type(error).__name__, error))
        return 0
    if args.github_output:
        # engineLive: the stages the engine owns in this batch; the workflow skips its own job for each
        with open(args.github_output, 'a') as out:
            out.write('engineLive=,verdict,\n')
    engine, kit = side['engine'], side['kit']
    print('engine verdict %s (live): %s (red %s, flaky %s); kit: %s; %s' % (
        args.project, engine['verdict'], engine['red'], engine['flaky'], kit['verdict'],
        'same' if not side['differences'] else 'DIFFERENT: ' + '; '.join(d['kind'] for d in side['differences'])))
    return 0


def cmd_enroll(args):
    site = projects.site_config()
    site_path = Path(os.path.realpath(args.site or site.source()))
    beside = site.system().sibling(str(site_path))
    path, section = (Path(beside), 'projects') if beside else (site_path, 'enrolled')
    site.system().refuse_release(path)
    data = site.load(str(site_path))
    branch = args.branch or gh_api('repos/' + args.repo, '--jq', '.default_branch').strip()
    tree = FolderTree(args.tree) if args.tree else GitHubTree(args.repo, branch)
    try:
        name = projects.read(args.project, branch, tree)['project']
    except projects.ProjectError as error:
        print('not enrolled: %s has no valid project file' % tree.label)
        print_problems(error.problems, sys.stdout)
        return 2
    row = {'github': args.repo, 'repo_id': args.repo_id or int(gh_api('repos/' + args.repo, '--jq', '.id')),
           'branch': branch}
    if args.checkout:
        row['checkout'] = args.checkout
    if args.own_gate:
        row['gate'] = 'own'
    old = data['enrolled'].get(name)
    # resources, type and notes are the site's own edits of a row: this command cannot set them and does not drop them
    row.update((key, value) for key, value in (old or {}).items() if key in ('resources', 'type') or key.startswith('_'))
    site.enrolled({**data, 'enrolled': {name: row}})
    other = [n for n, r in site.table('enrolled', data=data).items()
             if n != name and r.get('github', '').lower() == args.repo.lower()]
    if other:
        raise ValueError('%s is already enrolled as %s' % (args.repo, other[0]))
    if old == row:
        print('already enrolled: ' + name)
    elif old is not None and not args.replace:
        raise ValueError('%s is enrolled with another row (%s); --replace writes this one'
                         % (name, json.dumps(old, sort_keys=True)))
    else:
        written = {'repo': row['github'], **{k: v for k, v in row.items() if k != 'github'}} if beside else row
        site.system().write(str(path), [((section, name), written)], system=bool(beside))
        print('enrolled %s in %s' % (name, path))
    print(json.dumps({name: row}, indent=2))
    return 0


def cmd_rules(args):
    print(json.dumps(rules.RULES, indent=2, sort_keys=True))
    return 0


def cmd_explain(args):
    meaning = config.explain(args.name)
    if meaning is None:
        print('unknown problem code or config key: ' + args.name, file=sys.stderr)
        return 1
    print(meaning)
    return 0


def main(argv=None):
    import recover
    parser = argparse.ArgumentParser(prog='ci', description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)

    def tree_args(p):
        p.add_argument('--tree')
        p.add_argument('--repo')
        p.add_argument('--ref')
        p.add_argument('--file', help='check this file instead of .ci/factory.json of the tree')

    for name, invalid_exit in (('validate', 2), ('validate-config', 1)):
        p = sub.add_parser(name)
        tree_args(p)
        p.add_argument('--project')
        p.add_argument('--json', action='store_true')
        p.set_defaults(func=cmd_validate, invalid_exit=invalid_exit)
    p = sub.add_parser('plan')
    p.add_argument('stage', choices=['gate', 'batch'])
    tree_args(p)
    p.add_argument('--changed', nargs='*')
    p.set_defaults(func=cmd_plan)
    p = sub.add_parser('verdict')
    p.add_argument('--project', required=True)
    p.add_argument('--parts', required=True)
    p.add_argument('--plan')
    p.add_argument('--jobs')
    p.add_argument('--record', required=True)
    p.add_argument('--repo', default='.')
    p.add_argument('--github-output')
    p.set_defaults(func=cmd_verdict)
    p = sub.add_parser('enroll')
    p.add_argument('repo', metavar='OWNER/REPO')
    p.add_argument('--site', help='the site file (default: the one this installation reads)')
    p.add_argument('--project', help='refuse a project file with another project id')
    p.add_argument('--branch', help="the project's branch (default: the repository's default branch)")
    p.add_argument('--repo-id', type=int, help='the GitHub repository id (default: read from GitHub)')
    p.add_argument('--tree', help='a checkout of the branch to read the project file from (default: GitHub)')
    p.add_argument('--checkout', help='the controller checkout, when it is not <pipeline.checkouts>/<project>')
    p.add_argument('--own-gate', action='store_true', help="the project's own tool gates it, not the PR gate")
    p.add_argument('--replace', action='store_true', help='overwrite a different row of the same project')
    p.set_defaults(func=cmd_enroll)
    sub.add_parser('rules').set_defaults(func=cmd_rules)
    p = sub.add_parser('explain')
    p.add_argument('name', metavar='NAME')
    p.set_defaults(func=cmd_explain)
    recover.arguments(sub.add_parser('batch', help='the post-merge batch with bisect, revert and a handback'))
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (TreeError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print('error: ' + str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
