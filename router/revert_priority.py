"""Classify automatic revert gates without changing their resource asks."""
import site_config

def admission_class(repo, task, lane, env, config):
    rule = config.get('revert_gate_priority') or {}
    if not rule.get('enabled') or repo != rule.get('repo') or lane != 'gate':
        return ''
    tag = str(env.get(rule.get('env', site_config.get('projects.revert_gate_env')), ''))
    return 'revert' if tag == '1' or str(task or '').startswith(rule.get('task_prefix', 'auto-revert-')) else ''
