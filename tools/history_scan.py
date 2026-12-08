"""Scan the history/ and state/ trees and print only counts by class.

Usage: python3 -I tools/history_scan.py TREE [--selftest]
SCAN3_WORDS is an optional case-insensitive regex for account, host, or project names.
Counts include each observation in paths, raw text, and decoded JSON.
"""

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path


KEY = r'(?:[A-Za-z0-9_.-]*(?:token|secret|passw(?:or)?d|credential|api[_-]?key|apikey|auth(?!or)|private[_-]?key|access[_-]?key)[A-Za-z0-9_.-]*|[A-Za-z0-9_.-]*[a-z0-9_-]Key|[A-Za-z0-9_.-]*[_-]key|(?:[A-Za-z0-9_.-]*[_.-])?(?:session|passphrase))'
NOT_RED = r'(?!\[redacted\])'
PATTERNS = {
    'bot-token': r'\d{8,12}(?::|%3[aA])[A-Za-z0-9_-]{30,}',
    'bearer-basic': r'(?i)\b(?:bearer|basic)\s+' + NOT_RED + r'[A-Za-z0-9+/=._~-]{8,}',
    'authorization-value': r'(?i)authorization["\']?\s*[:=]\s*["\']?(?!(?:bearer|basic)\s+\[redacted\])' + NOT_RED + r'(?!\[)\S{6,}',
    'cookie': r'(?i)\b(?:set-)?cookie\s*:\s*' + NOT_RED + r'\S',
    'curl-credentials': r'(?i)curl\b[^\n]*?\s(?:-u\s*|--user[\s=]+)' + NOT_RED + r'["\']?[^\s"\']+:',
    'url-userinfo': r'[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@"\']+:[^/\s@"\']+@',
    'signed-query': r'(?i)[?&](?:x-amz-signature|x-goog-signature|sig|signature|se|sv|token|access_token|key|code|policy|key-pair-id)=' + NOT_RED + r'[^&\s"\'\]]{6,}',
    'webhook': (
        r'(?i)(?:\b(?:hooks|webhooks?)\.[a-z0-9-]+(?:\.[a-z0-9-]+)+/|/api/webhooks/)'
        + NOT_RED + r'[^\s\[\]"\']'
        + r'|/(?:hooks|webhooks?)/' + NOT_RED + r'[A-Za-z0-9_%-]{6,}'
    ),
    'chat-id-100': r'-100\d{7,}',
    'keyed-chat-id': r'(?i)chat[_-]?id["\']?\s*[:=]\s*["\']?-?\d{5,}',
    'home-path': r'/(?:Users|home)/[A-Za-z0-9_.-]+/|/root/',
    'github-token': r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})',
    'provider-token': r'\b(?:AKIA[A-Z0-9]{16}|xox[abprs]-[A-Za-z0-9-]{8,}|sk-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{30,}|glpat-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{30,})',
    'jwt': r'eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}',
    'pem': r'-----BEGIN [A-Z ]*PRIVATE KEY',
    'keyed-scalar': r'(?<![\w.-])' + KEY + r'["\']?\s*[:=]\s*' + NOT_RED + r'(?![\[{(\s])["\']?[A-Za-z0-9+/=._~-]{6,}',
    'keyed-structure': r'(?<![\w.-])' + KEY + r'["\']?\s*[:=]\s*' + NOT_RED + r'[\[{(]',
    'keyed-open-at-eol': r'(?<![\w.-])' + KEY + r'["\']?\s*[:=]\s*$',
    'email': r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}',
    'private-ip': r'(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}(?![\d.])',
    'internal-domain': r'(?i)\b[a-z0-9-]+\.(?:ts\.net|local|lan|internal|home\.arpa)\b',
}


def compile_patterns(words):
    patterns = {name: re.compile(pattern, re.M) for name, pattern in PATTERNS.items()}
    patterns['account-words'] = re.compile(words or r'(?!)', re.I | re.M)
    return patterns


def scan_text(text, patterns, counts):
    for name, pattern in patterns.items():
        counts[name] += sum(1 for _ in pattern.finditer(text))


def scan_document(document, folder, patterns, counts, totals):
    is_history = folder == 'history'
    totals['history_records'] += is_history
    history_record = is_history and isinstance(document, dict) and document.get('kind') in ('landing', 'batch', 'deploy')
    values = [document]
    while values:
        value = values.pop()
        if isinstance(value, dict):
            for key in value:
                scan_text(key, patterns, counts)
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
        elif isinstance(value, str):
            scan_text(value, patterns, counts)
            if value == '[redacted]':
                totals['whole-field'] += 1
                totals['history-whole-field'] += history_record
            else:
                totals['marker-inside-text'] += value.count('[redacted]')
        elif isinstance(value, int) and not isinstance(value, bool):
            counts['chat-id-100'] += bool(patterns['chat-id-100'].fullmatch(str(value)))


def scan_file(text, folder, patterns, counts, totals):
    try:
        document = json.loads(text)
    except ValueError:
        for line in text.split('\n'):
            if not line.strip():
                continue
            try:
                document = json.loads(line)
            except ValueError:
                totals['unparsed_lines'] += 1
                scan_text(line, patterns, counts)
            else:
                scan_document(document, folder, patterns, counts, totals)
    else:
        scan_document(document, folder, patterns, counts, totals)
    scan_text(text.replace(r'\"', '"').replace(r'\n', '\n'), patterns, counts)


def walk_error(error):
    raise error


def scan_tree(tree, patterns):
    counts, totals = Counter(), Counter()
    for folder in ('history', 'state'):
        start = tree / folder
        if start.is_symlink():
            continue
        if not start.exists():
            continue
        for directory, _, names in os.walk(start, onerror=walk_error):
            for name in names:
                path = Path(directory) / name
                if path.is_symlink() or not path.is_file():
                    continue
                totals['files'] += 1
                scan_text(path.relative_to(tree).as_posix(), patterns, counts)
                scan_file(path.read_text(encoding='utf-8', errors='replace'), folder, patterns, counts, totals)
    return counts, totals


def selftest():
    patterns = compile_patterns(r'\bfixtureword\b')
    samples = (
        '123456789:' + 'A' * 35, 'Authorization: raw-auth-value', 'Bearer abcdefghij',
        'curl -uU:Pw http://x', 'https://u:p' + '@h/x', '/api/webhooks/fixture', 'chat_id=123456789',
        '-100' + '0' * 10, '/home/' + 'demo-user/x', 'gh' + 'p_' + 'a' * 30, 'AK' + 'IA' + 'B' * 16,
        'eyJabcdefghij.eyJabcdefghij.abcdefghij', '-----BEGIN RSA PRIVATE KEY',
        'api_token=abcdef123', 'password: {"v": 1}', '"credentials": ', 'a' + '@example.invalid',
        '.'.join(('10', '1', '2', '3')), 'box.local', 'cookie: x=1', '?signature=fixtureSignature', 'FIXTUREWORD',
    )
    counts = Counter()
    for sample in samples:
        scan_text(sample, patterns, counts)
    missed = [name for name in patterns if not counts[name]]
    marker = ('api_token: [redacted] Authorization: Bearer [redacted] /hooks/[redacted] '
              'https://hooks.example.invalid/[redacted] /api/webhooks/[redacted]')
    marker_matches = sum(bool(pattern.search(marker)) for pattern in patterns.values())
    print('selftest classes hit: %d of %d' % (len(patterns) - len(missed), len(patterns)))
    for name in missed:
        print('class %-20s 0' % name)
    print('selftest marker_matches=%d' % marker_matches)
    return int(bool(missed or marker_matches))


class ScanParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, 'usage: history_scan.py TREE [--selftest]\n')


def main():
    parser = ScanParser(prog='history_scan.py', description=__doc__.splitlines()[0])
    parser.add_argument('tree', type=Path)
    parser.add_argument('--selftest', action='store_true')
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    try:
        patterns = compile_patterns(os.environ.get('SCAN3_WORDS'))
    except re.error:
        print('Invalid SCAN3_WORDS expression.', file=sys.stderr)
        return 2
    try:
        if not args.tree.is_dir():
            raise OSError
        counts, totals = scan_tree(args.tree, patterns)
    except (OSError, ValueError, RecursionError):
        print('Cannot scan the history tree.', file=sys.stderr)
        return 1

    print('files=%d history_records=%d unparsed_lines=%d' %
          (totals['files'], totals['history_records'], totals['unparsed_lines']))
    for name in patterns:
        print('class %-20s %d' % (name, counts[name]))
    print('redacted: whole-field=%d (history records %d) marker-inside-text=%d' %
          (totals['whole-field'], totals['history-whole-field'], totals['marker-inside-text']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
