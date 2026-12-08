"""History records of the pipeline: their shape, redaction, caps and the append-only day files.

Pure: callers read the stores and pass the data in. pipeline/history_sync.py writes the result to a private Git
repository once a day, so CI history outlives the local retention of the stores.

Record (one JSON object per line, canonical JSON): schema, kind (landing | batch | deploy), id
("<kind>:<project>:<key>"), project, at (UTC ISO time; it picks the day file), source (the store).
Day file: history/<project>/<UTC day of at>.jsonl. State file copies: state/<path relative to the home>.

The export contains structured facts and bounded text fields. Run logs stay on the host.
"""
import hashlib
import ipaddress
import json
import math
import re
import unicodedata
from datetime import datetime, timezone
from urllib.parse import unquote, unquote_plus

from .history_scan import scan, scan_file, scan_value
from .verdict import infra_patterns

SCHEMA = 2
TESTS_PER_RUN = 50
TEST_ID_CHARS = 200
TEXT_CHARS = 300
DAY_FILE_BYTES = 1024 * 1024
STATE_FILE_BYTES = 4 * 1024 * 1024

REDACTED = '[redacted]'
HOST = '[host]'
HOME_PATH = '[home]'
_SECRET_FIELDS = (r'authorization|auth|cookie|password|passwd|secret|token|api[_-]?key|'
                  r'access[_-]key|private[_-]key|credential')
_KEY_SUFFIX = r'[_-]key|(?-i:(?<=[A-Za-z0-9])Key)'
SECRET_NAME = re.compile(_SECRET_FIELDS + r'|(?:^|[_.-])(?:session|passphrase)$|(?:' + _KEY_SUFFIX + r')$', re.I)
_CHAT_ID = re.compile(r'-100\d{7,}(?::\d+)?')
_CHAT_NAME = r'(?:[A-Za-z0-9_.-]*[_.-])?chat[_-]?id'
_NAME = (r'(?:[A-Za-z0-9_.-]*(?:' + _SECRET_FIELDS + r'|[_-]key)[A-Za-z0-9_.-]*|'
         r'[A-Za-z0-9_.-]+(?-i:(?<=[A-Za-z0-9])Key)|(?:[A-Za-z0-9_.-]*[_.-])?(?:session|passphrase))')
_BRACKET_ASSIGNMENT = re.compile(r'''(?<![\w.-])([A-Za-z0-9_.-]+)['"]?[ \t]*[:=][ \t]*(?=[\[{(])''')
_CLOSER = {'[': ']', '{': '}', '(': ')'}
_LINE_END = re.compile(r'[\r\n]')
_JSON_STRING = re.compile(r'"(?:\\[^\r\n]|[^"\\\r\n])*"')
_VALUE = r"""(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'(?:\\[^\r\n]|[^'\\\r\n])*'|[^\s"',;&\]}]+)"""
_OCTET = r'(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)'
_URL = re.compile(r"""(?i)(?<![a-z0-9])(https?://[^/\s<>'"\[\]?#]+)((?:\[redacted\]|[^\s<>'"\[\]])*)""")
_WEBHOOK_PATH = re.compile(r'(?i)/(?:hooks/|webhooks?(?:b2)?(?:/|$))')
_WEBHOOK_HOST = re.compile(r'(?:^|\.)(?:hooks|webhooks?)\.')
_RELATIVE_WEBHOOK = re.compile(r'''(?i)(?<![\w/.-])(/?(?:[\w.%-]+/)*(?:hooks|webhooks?)/)'''
                               r'''(?!\[redacted\])[^\s"'<>[\]]+''')
_SIGNED_PARAMS = frozenset(('sig', 'signature', 'token', 'access_token', 'auth_token', 'oauth_token', 'id_token',
                            'x-amz-signature', 'x-amz-credential', 'x-amz-security-token', 'x-goog-signature',
                            'x-goog-credential', 'key', 'code', 'chatid', 'chat_id', 'chat-id'))
SECRETS = [
    (re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)'), REDACTED),
    (re.compile(r'(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})'), REDACTED),
    (re.compile(r'(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])'), REDACTED),
    (re.compile(r'(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]+'), REDACTED),
    (re.compile(r'(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}'), REDACTED),
    (re.compile(r'(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'), REDACTED),
    (re.compile(r'(?<!\d)\d{8,12}(?::|%3[Aa])[A-Za-z0-9_-]{35,}'), REDACTED),
    (re.compile(r'\b(?:access|public|link)-(?:sandbox|development|production)-[0-9a-f-]{8,}\b'), REDACTED),
    (re.compile(r'\bnpm_[A-Za-z0-9]{36,}\b'), REDACTED),
    (_CHAT_ID, REDACTED),
    (re.compile(r'''(?i)(?<![\w.-])(''' + _CHAT_NAME + r'''['"]?[ \t]*[:=][ \t]*)['"]?-?[0-9]+['"]?'''), r'\1' + REDACTED),
    (re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@'), r'\1' + REDACTED + '@'),
    (re.compile(r"""(?i)((?<![a-z0-9])curl\b[^\r\n]*?(?:[ \t]-u[ \t]*|[ \t]--user[ =]+))(?!\[redacted\])"""
                + _VALUE), r'\1' + REDACTED),
    (re.compile(r'(?im)(\b(?:set-)?cookie[ \t]*:[ \t]*)(?!\[redacted\])[^\r\n]+'), r'\1' + REDACTED),
    (re.compile(r'(?i)((?<![a-z0-9])machine\s+\S+[^\r\n]*?\bpassword[ \t]+)(?!\[redacted\])' + _VALUE), r'\1' + REDACTED),
    (re.compile(r'''(?i)(?<![\w.-])(''' + _NAME + r'''['"]?[ \t]*[:=][ \t]*)'''
                r'(?![\[{(])(?:(?:bearer|basic)[ \t]+)?' + _VALUE), r'\1' + REDACTED),
    (re.compile(r'''(?i)(?<![\w.-])(key['"]?[ \t]*[:=][ \t]*)['"]?[A-Za-z0-9_-]{32,}'''), r'\1' + REDACTED),
    (re.compile(r'(?i)(?<![a-z0-9-])(--' + _NAME + r'[ \t]+)(?!\[redacted\])' + _VALUE), r'\1' + REDACTED),
    (re.compile(r'(?i)((?<![a-z0-9])(?:bearer|basic)\s+)(?!\[redacted\])' + _VALUE), r'\1' + REDACTED),
    (re.compile(r'(?<![A-Za-z0-9_])([A-Z][A-Z0-9_]+)=(?!\[redacted\])("[^"]*"|\'[^\']*\'|[^\s"]*)'),
     r'\1=' + REDACTED),
]
HOMES = [
    (re.compile(r"""/(?:Users|(?:var/)?home)/[^/\s"':<>()\[\]{},;]+"""), HOME_PATH),
    (re.compile(r'(?<![A-Za-z0-9_.~-])/root(?![A-Za-z0-9_.-])'), HOME_PATH),
]
HOSTS = [
    ('ipv4', re.compile(r'(?<![\d.])(?:' + _OCTET + r'\.){3}' + _OCTET + r'(?!\d|\.\d)'), HOST),
    ('user-at-host', re.compile(r'(?<![A-Za-z0-9_.%+-])[A-Za-z_][A-Za-z0-9_.-]*@(?!v\d)[A-Za-z][A-Za-z0-9-]*'
                                r'(?:\.[A-Za-z0-9-]+)*'), HOST),
    ('private-host-name', re.compile(r'(?<![A-Za-z0-9_.-])[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:ts\.net|local|lan|internal)'
                                     r'(?![A-Za-z0-9_.-])'), HOST),
]
IPV6_CANDIDATE = re.compile(r'(?<![A-Za-z0-9_:.])[0-9A-Fa-f:]{2,39}(?![A-Za-z0-9_:])')


def _ipv6(text):
    """True for a full or compressed IPv6 address with at least two groups (not a time, a key or a bare `::`)."""
    if text.count(':') < 2 or sum(1 for group in text.split(':') if group) < 2:
        return False
    if '::' not in text and text.count(':') != 7:
        return False
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def _redact_url(match):
    origin, rest = match.groups()
    host = origin.rsplit('@', 1)[-1].split('://', 1)[-1].split(':', 1)[0].lower()
    path, separator, query = rest.partition('?')
    if _WEBHOOK_PATH.search(unquote(path)) or _WEBHOOK_HOST.search(host):
        return origin + ('/' + REDACTED if rest else '')
    if separator and any(unquote_plus(param.partition('=')[0]).lower() in _SIGNED_PARAMS
                         for param in re.split(r'&(?:amp;)?', query.partition('#')[0])):
        return origin + path + '?' + REDACTED
    return match.group(0)


def _structure_end(text, start):
    newline = _LINE_END.search(text, start)
    line_end = newline.start() if newline else len(text)
    pending, quote, escaped = [], None, False
    for i in range(start, line_end):
        char = text[i]
        if quote:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char in _CLOSER:
            pending.append(_CLOSER[char])
        elif char in ']})':
            if char != pending.pop():
                break
            if not pending:
                return i + 1
    return line_end


def _redact_structures(text):
    output, end = [], 0
    for match in _BRACKET_ASSIGNMENT.finditer(text):
        start = match.end()
        if match.start() < end or not SECRET_NAME.search(match[1]) or text.startswith(REDACTED, start):
            continue
        output.extend((text[end:start], REDACTED))
        end = _structure_end(text, start)
    return ''.join(output) + text[end:] if output else text


def _redact_embedded_string(match, roots):
    literal = match[0]
    if '\\"' not in literal:
        return literal
    try:
        decoded = json.loads(literal)
    except ValueError:
        return literal
    clean = _redact_text(decoded, roots)
    return json.dumps(clean, ensure_ascii=False) if clean != decoded else literal


def _redact_text(text, roots):
    if '\\"' in text:
        text = _JSON_STRING.sub(lambda match: _redact_embedded_string(match, roots), text)
    text = _redact_structures(text)
    for root in roots:
        text = re.sub(re.escape(root) + r'(?:/|(?![A-Za-z0-9_.-]))', lambda m: '' if m.group(0).endswith('/') else '.',
                      text)
    text = _URL.sub(_redact_url, text)
    text = _RELATIVE_WEBHOOK.sub(r'\1' + REDACTED, text)
    for pattern, replacement in SECRETS + HOMES:
        text = pattern.sub(replacement, text)
    for _, pattern, replacement in HOSTS:
        text = pattern.sub(replacement, text)
    return IPV6_CANDIDATE.sub(lambda m: HOST if _ipv6(m.group(0)) else m.group(0), text)


def redact(value, roots=()):
    """Scrub a JSON value. Replace the whole value of each secret field. Render checkout paths relative."""
    roots = sorted({root.rstrip('/') for root in roots if root and root.rstrip('/')}, key=len, reverse=True)
    return _redact(value, roots)


def _secret_field(key):
    return isinstance(key, str) and (SECRET_NAME.search(key) or
                                     re.fullmatch(_CHAT_NAME, key, re.I))


def _redact(value, roots):
    if isinstance(value, str):
        return _redact_text(value, roots)
    if isinstance(value, list):
        return [_redact(item, roots) for item in value]
    if isinstance(value, dict):
        return {_redact_text(key, roots) if isinstance(key, str) else key:
                REDACTED if _secret_field(key) else _redact(item, roots)
                for key, item in value.items()}
    if isinstance(value, (int, float)) and _CHAT_ID.search(str(value)):
        return REDACTED
    return value


_TEXT_TYPE = {dict: 'object', list: 'array', tuple: 'array', bool: 'boolean',
              int: 'number', float: 'number', type(None): 'null'}
_TEXT_NEWLINE = re.compile(r'[\r\n\N{NEXT LINE}\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}]')


def text(value, roots=()):
    if type(value) is not str:
        if isinstance(value, str):
            return 'string'
        return _TEXT_TYPE.get(type(value), 'object')
    line = _TEXT_NEWLINE.split(value, maxsplit=1)[0]
    line = ''.join(char for char in line if unicodedata.category(char) not in ('Cc', 'Cf', 'Cs'))
    bounded = line[:TEXT_CHARS]
    if len(line) > TEXT_CHARS and not line[TEXT_CHARS].isspace() and ' ' in bounded:
        # A credential split at the cap may lose the suffix that identifies it.
        bounded = bounded.rsplit(' ', 1)[0]
    clean = redact(bounded, roots)
    clipped = clean[:TEXT_CHARS]
    if len(clean) > TEXT_CHARS:
        mark = clipped.rfind('[')
        if mark >= 0 and clean[mark:].startswith(REDACTED) and TEXT_CHARS - mark < len(REDACTED):
            return clipped[:mark]
    return clipped


_TEST_SHAPE = re.compile(r'[A-Za-z0-9_./:@#\[\](),-]+(?: [A-Za-z0-9_./:@#\[\](),-]+)*')
_TEST_SCOPED_LINE = re.compile(r'[A-Za-z0-9_-]+\([A-Za-z0-9_,-]+\):[0-9]+')
_TEST_DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def valid_test_id(value):
    if not isinstance(value, str) or len(value) > TEST_ID_CHARS or not _TEST_SHAPE.fullmatch(value):
        return False
    name = value.removeprefix('node:')
    if value.startswith('sha256:'):
        return _TEST_DIGEST.fullmatch(value) is not None
    if not name or '://' in name or not re.match(r'\(?[A-Za-z0-9_./]', name):
        return False
    head = name.split(' ', 1)[0]
    if ' ' not in name:
        return True
    qualified = any(separator in head for separator in ('/', '.', '::')) or _TEST_SCOPED_LINE.fullmatch(head)
    return bool(qualified and re.search(r'(?<!:):(?!:) ', name) is None)


def test_id(value, roots=(), counts=None):
    if type(value) is not str:
        if counts is not None:
            counts['wrong type'] += 1
        return None
    if valid_test_id(value) and redact(value, roots) == value:
        return value
    if counts is not None:
        counts['test names hashed'] += 1
    raw = value.removeprefix('node:')
    return 'sha256:' + hashlib.sha256(raw.encode('utf-8', errors='surrogatepass')).hexdigest()


def test_ids(values, roots, counts, limit=None):
    if not isinstance(values, list):
        return []
    names = (test_id(value, roots, counts) for value in values)
    return sorted({name for name in names if name is not None})[:limit]


def number(value):
    return value if type(value) is int or (type(value) is float and math.isfinite(value)) else None


def integer(value):
    return value if type(value) is int else None


def host_class(value):
    return value if value in ('linux', 'darwin', 'macos', 'windows') else None


def parse(text):
    """An ISO time; Python 3.9 (the Mac hosts) does not read a trailing Z."""
    return datetime.fromisoformat(text[:-1] + '+00:00' if text.endswith('Z') else text)


def iso(value):
    """A time (ISO text or an aware datetime) as UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    moment = parse(value) if isinstance(value, str) else value
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def record(kind, project, key, at, source, **fields):
    return {'schema': SCHEMA, 'kind': kind, 'id': '%s:%s:%s' % (kind, project, key), 'project': project,
            'at': iso(at), 'source': source, **fields}


def landing(project, commit, at, pr, title, gate=None, batch=None, roots=(), *, merged_at=None):
    return record('landing', text(project, roots), commit, at, 'git', pr=pr, title=text(title, roots),
                  commit=commit, merged_at=iso(merged_at or at), gate=gate, batch=batch)


def _batch_context(stored, roots):
    fields = {'mode': text(stored['mode'], roots)} if 'mode' in stored else {}
    if stored.get('startedAt'):
        fields['started_at'] = iso(stored['startedAt'])
    return fields


def batch_summary(stored, merged_at, roots=(), counts=None):
    seconds = (parse(stored['completedAt']) - parse(merged_at)).total_seconds()
    recovery = stored.get('recovery') or {}
    return {'id': text(stored['id'], roots), 'verdict': text(stored['verdict'], roots), **culprit_fields(recovery, roots),
            'revert_pr': integer((recovery.get('revert') or {}).get('pr')),
            'flaky': test_ids(stored.get('flaky'), roots, counts),
            'seconds_from_merge': int(seconds), **_batch_context(stored, roots)}


def culprit_fields(recovery, roots):
    culprits = recovery.get('culprits') or []
    return {'culprit': text(culprits[0]['sha'], roots) if culprits else None}


def infra_codes():
    return frozenset(code for code, _ in infra_patterns()) | {'unclassified'}


def reason_codes():
    return infra_codes() | {'no-host', 'tree-copy'}


def run_facts(source, roots, counts):
    facts = {}
    for key, value in (('exit', integer(source.get('exit'))), ('seconds', number(source.get('seconds'))),
                       ('run_seconds', number(source.get('run_s'))), ('host_class', host_class(source.get('host_class'))),
                       ('attempts', integer(source.get('attempts')))):
        if value is not None:
            facts[key] = value
    if isinstance(source.get('tests'), list):
        facts['tests'] = test_ids(source['tests'], roots, counts, TESTS_PER_RUN)
    reason = source.get('reason_code')
    if isinstance(reason, str) and reason in reason_codes():
        facts['reason'] = reason
    return facts


def batch(project, stored, log_ref, roots=(), counts=None):
    runs = []
    for row in stored.get('rows', []):
        result = row['result']
        run = {'spec': text(row['spec'], roots), 'result': text(result, roots), **run_facts(row, roots, counts)}
        if result in ('failed', 'infra', 'flaky'):
            failure = row.get('failure_class')
            run['failure_class'] = (failure if failure in ('red', 'infra', 'timeout', 'budget')
                                    else 'infra' if result == 'infra' else 'red')
            paths = row.get('logs') or []
            if result == 'flaky':
                paths = paths[:1]
            ref = next((ref for path in reversed(paths) if (ref := log_ref(path))), None)
            if ref is not None:
                run['log_ref'] = ref
        runs.append(run)
    recovery = stored.get('recovery') or {}
    infra = stored.get('infraClasses')
    codes = infra_codes()
    classes = ({'infraClasses': sorted({code for code in infra if isinstance(code, str) and code in codes})}
               if isinstance(infra, list) else {})
    landings = stored['landings']
    if isinstance(landings, list):
        landings = [text(sha, roots) for sha in landings]
    else:
        landings = integer(landings)
    return record('batch', text(project, roots), text(stored['id'], roots), stored['completedAt'], 'merge-batch',
                  tip=text(stored['tip'], roots), base=text(stored['base'], roots), landings=landings,
                  verdict=text(stored['verdict'], roots), completed_at=iso(stored['completedAt']),
                  flaky=test_ids(stored.get('flaky'), roots, counts), **culprit_fields(recovery, roots),
                  revert_pr=integer((recovery.get('revert') or {}).get('pr')), runs=runs,
                  **_batch_context(stored, roots), **classes)


def gate(posted, suites, log_ref, roots=(), counts=None):
    key = posted.get('key')
    keys, _, _ = (key if isinstance(key, str) else '').partition(' selection:')
    # A suite key ends in '#' and the digest of its command (gh-tools/pr_gate.py suite_key); the newest run counts.
    by_trees = {}
    for name, result in sorted(suites.items(), key=lambda item: number(item[1].get('epoch')) or 0):
        by_trees[name.partition('#')[0]] = result
    rows = []
    for token in keys.split():
        result = suites.get(token) or by_trees.get(token)
        if result is None:
            continue
        verdict = text(result.get('verdict'), roots)
        row = {'suite': text(token.split(':', 1)[0], roots), 'verdict': verdict,
               'seconds': None, 'attempts': integer(result.get('attempts')), **run_facts(result, roots, counts)}
        if verdict != 'pass' or result.get('failed_first'):
            if verdict == 'pass':
                row['failure_class'] = 'red'
                source = result['failed_first'][-1]
            else:
                row['failure_class'] = ('budget' if 'time_limit' in result or verdict == 'budget'
                                        else {'fail': 'red', 'timeout': 'timeout'}.get(verdict, 'infra'))
                source = result.get('log')
            ref = log_ref(source)
            if ref is not None:
                row['log_ref'] = ref
        rows.append(row)
    seconds = [row['seconds'] for row in rows if row['seconds'] is not None]
    return {'verdict': text(posted.get('state'), roots), 'seconds': max(seconds) if seconds else None, 'suites': rows}


DEPLOY_OFFSET_TIME = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:?\d\d)(?!\d)')
DEPLOY_NAMED_ZONE_TIME = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ([A-Z]{1,5})\b')
_RELEASE = r'[0-9a-f]{7,40}'
_RELEASE_ACTION = re.compile(r'^(deploy|rollback)(?: release)?(?: (' + _RELEASE + r'))?(?=\s|$)')
_PREVIOUS = re.compile(r'\s+\(previous: (?:releases/)?(' + _RELEASE + r'|none)\)')
_WINDOW = re.compile(r'^(?:[\w-]+(?: \d+)?: )?router window ([A-Za-z0-9][A-Za-z0-9_.-]{0,79})(?=[:\s]|$)')
_PHASE = re.compile(r'^(?:(?:[\w.-]+) )?(START|END|live)(?=[:\s]|$)')
_OUTCOME = re.compile(r'^(?:result[=: ]+)?(success|failure|failed|aborted|passed|skipped)(?=[:;,\s]|$)', re.I)


def deploy_time(line, local_zones=()):
    """The UTC time at the start of a deploy log line, else None. A named zone counts when it is UTC, GMT or Z,
    or one of `local_zones` (the host's own zone names; the deploy log writes local time)."""
    found = DEPLOY_OFFSET_TIME.match(line)
    if found:
        return datetime.strptime(found.group(1), '%Y-%m-%dT%H:%M:%S%z').astimezone(timezone.utc)
    found = DEPLOY_NAMED_ZONE_TIME.match(line)
    if not found:
        return None
    naive = datetime.strptime(found.group(1), '%Y-%m-%d %H:%M:%S')
    if found.group(2) in ('UTC', 'GMT', 'Z'):
        return naive.replace(tzinfo=timezone.utc)
    if found.group(2) in local_zones:
        return naive.astimezone(timezone.utc)
    return None


def deploy(line, at, roots=()):
    stamp = DEPLOY_OFFSET_TIME.match(line) or DEPLOY_NAMED_ZONE_TIME.match(line)
    body = line[stamp.end():].lstrip()
    fields = {'event': 'note'}
    action = _RELEASE_ACTION.match(body)
    if action:
        fields['event'] = action[1]
        if action[2]:
            fields['release'] = action[2]
            previous = _PREVIOUS.match(body, action.end())
            if previous:
                fields['previous_release'] = None if previous[1] == 'none' else previous[1]
                fields['result'] = 'applied'
    elif window := _WINDOW.match(body):
        fields['event'] = 'window'
        if window[1] in ('START', 'END', 'live'):
            rest = body[window.start(1):]
        else:
            fields['window'] = text(window[1], roots)
            rest = body[window.end():].lstrip()
        phase = _PHASE.match(rest)
        if phase:
            fields['event'] = 'window-' + phase[1].lower()
            outcome = _OUTCOME.match(rest[phase.end():].lstrip(': '))
            if outcome:
                fields['result'] = outcome[1].lower()
    key = hashlib.sha256(line.encode('utf-8')).hexdigest()[:16]
    return record('deploy', 'deploys', key, at, 'deploy-log', **fields)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def day_path(item):
    project = item['project']
    if not project or project in ('.', '..') or '/' in project or '\\' in project:
        raise ValueError('invalid history project')
    return 'history/%s/%s.jsonl' % (item['project'], item['at'][:10])


def _prefer_known(saved, current):
    return {**saved, **{key: value for key, value in current.items() if value is not None or key not in saved}}


def _keep_rows(saved, current, key):
    by_name = {row[key]: row for row in saved}
    rows = []
    for row in current:
        previous = by_name.pop(row[key], {})
        latest = _prefer_known(previous, row)
        if previous.get('tests') and 'tests' in row:
            tests = dict.fromkeys([*(row['tests'] or []), *previous['tests']])
            latest['tests'] = list(tests)[:TESTS_PER_RUN]
        rows.append(latest)
    return rows + list(by_name.values())


def _keep_details(saved, current):
    merged = _prefer_known(saved, current)
    if 'runs' in saved and 'runs' in current:
        merged['runs'] = _keep_rows(saved['runs'], current['runs'], 'spec')
    old_gate, gate = saved.get('gate'), current.get('gate')
    if old_gate and gate:
        merged['gate'] = _prefer_known(old_gate, gate)
        merged['gate']['suites'] = _keep_rows(old_gate['suites'], gate['suites'], 'suite')
    elif old_gate:
        merged['gate'] = old_gate
    old_batch, batch = saved.get('batch'), current.get('batch')
    if old_batch and batch and old_batch['id'] == batch['id']:
        merged['batch'] = _prefer_known(old_batch, batch)
    elif old_batch and not batch:
        merged['batch'] = old_batch
    return merged


_COMMON_FIELDS = frozenset(('schema', 'kind', 'id', 'project', 'at', 'source'))
_BATCH_CONTEXT = frozenset(('verdict', 'mode', 'started_at', 'culprit', 'revert_pr', 'flaky'))
_RUN_FIELDS = frozenset(('tests', 'reason', 'failure_class', 'exit', 'seconds', 'run_seconds', 'attempts',
                         'host_class', 'log_ref'))
_RECORD_FIELDS = {
    'landing': frozenset(('commit', 'merged_at', 'pr', 'title', 'gate', 'batch')),
    'batch': _BATCH_CONTEXT | {'tip', 'base', 'landings', 'completed_at', 'infraClasses', 'runs'},
    'deploy': frozenset(('event', 'release', 'previous_release', 'window', 'result')),
}


def valid_text(value, cap=TEXT_CHARS):
    return (isinstance(value, str) and len(value) <= cap and not _TEXT_NEWLINE.search(value)
            and all(unicodedata.category(char) not in ('Cc', 'Cf', 'Cs') for char in value))


def valid_values(fields, nested=(), lists=()):
    for key, value in fields.items():
        if key in nested or value is None or number(value) is not None or valid_text(value):
            continue
        if key not in lists or not isinstance(value, list) or not all(valid_text(item) for item in value):
            return False
    return True


def valid_log_ref(ref):
    return (isinstance(ref, dict) and ref.keys() == {'file', 'sha256'}
            and valid_text(ref['file']) and '/' not in ref['file']
            and isinstance(ref['sha256'], str) and re.fullmatch(r'[0-9a-f]{64}', ref['sha256']) is not None)


def valid_test_list(fields, key):
    return key not in fields or (isinstance(fields[key], list) and all(map(valid_test_id, fields[key])))


def valid_runs(rows, fields):
    codes = reason_codes()
    return isinstance(rows, list) and all(
        isinstance(row, dict) and row.keys() <= fields
        and valid_values(row, nested=('log_ref',), lists=('tests',))
        and valid_test_list(row, 'tests')
        and ('reason' not in row or row['reason'] in codes)
        and ('log_ref' not in row or valid_log_ref(row['log_ref']))
        for row in rows)


def safe_record_fields(item):
    kind = item['kind']
    if not item.keys() <= _COMMON_FIELDS | _RECORD_FIELDS[kind]:
        return False
    if not valid_text(item['id'], 2 * TEXT_CHARS + len('landing::')):
        return False
    if kind == 'batch':
        return (valid_values(item, nested=('id', 'runs'), lists=('landings', 'flaky', 'infraClasses'))
                and valid_test_list(item, 'flaky')
                and ('infraClasses' not in item or (isinstance(item['infraClasses'], list)
                                                    and set(item['infraClasses']) <= infra_codes()))
                and valid_runs(item.get('runs'), _RUN_FIELDS | {'spec', 'result'}))
    if kind == 'landing':
        if not valid_values(item, nested=('id', 'gate', 'batch')):
            return False
        gate, batch = item.get('gate'), item.get('batch')
        if gate is not None and (not isinstance(gate, dict) or not gate.keys() <= {'verdict', 'seconds', 'suites'}
                                 or not valid_values(gate, nested=('suites',))
                                 or not valid_runs(gate.get('suites'), _RUN_FIELDS | {'suite', 'verdict'})):
            return False
        if batch is not None and (not isinstance(batch, dict)
                                  or not batch.keys() <= _BATCH_CONTEXT | {'id', 'seconds_from_merge'}
                                  or not valid_values(batch, lists=('flaky',))
                                  or not valid_test_list(batch, 'flaky')):
            return False
        return True
    return valid_values(item, nested=('id',))


def day_records(contents):
    for line in contents.split('\n'):
        if not line:
            continue
        item = json.loads(line)
        if (not isinstance(item, dict) or item.get('schema') != SCHEMA or not isinstance(item.get('id'), str)
                or type(item.get('kind')) is not str or item['kind'] not in _RECORD_FIELDS):
            raise ValueError('unsupported history record schema')
        yield item


def merge_day(existing, records, cap=DAY_FILE_BYTES):
    """Append changed records. The last line per ID keeps details that the current source lacks."""
    last = {}
    for item in day_records(existing):
        line = canonical(item)
        record_id = item['id']
        saved, _ = last.get(record_id, ({}, ''))
        last[record_id] = _keep_details(saved, item), line
    text = existing if not existing or existing.endswith('\n') else existing + '\n'
    size, skipped = len(text.encode('utf-8')), 0
    for item in sorted(records, key=lambda r: (r['at'], r['id'])):
        record_id = item['id']
        saved, last_line = last.get(record_id, ({}, ''))
        merged = _keep_details(saved, item)
        line = canonical(merged)
        if line == last_line:
            continue
        length = len(line.encode('utf-8')) + 1
        if size + length > cap:
            skipped += 1
            continue
        text += line + '\n'
        size += length
        last[record_id] = merged, line
    return text, skipped
