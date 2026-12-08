import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / 'tools' / 'history_scan.py'


class HistoryScan(unittest.TestCase):
    def run_scan(self, tree, *args, words=''):
        result = subprocess.run(
            [sys.executable, '-I', '-B', str(TOOL), str(tree), *args],
            capture_output=True, text=True, env={'SCAN3_WORDS': words},
        )
        self.assertEqual(result.returncode, 0)
        self.assertTrue(not result.stderr, 'scanner wrote to stderr')
        return result.stdout

    def test_selftest(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.run_scan(directory, '--selftest')
        self.assertEqual(output.splitlines(), ['selftest classes hit: 22 of 22', 'selftest marker_matches=0'])

    def test_fixture_counts_without_matched_values(self):
        plants = {
            'bot-token': '999999999:' + 'F' * 35,
            'bearer-basic': 'Basic fixtureBasicValue',
            'authorization-value': 'Authorization: fixtureAuthValue',
            'cookie': 'Cookie: probe=fixtureCookieValue',
            'curl-credentials': ' '.join(('curl', '--user', 'example:fixtureCurlValue', 'https://example.invalid')),
            'url-userinfo': 'https://example:fixtureUrlValue' + '@example',
            'signed-query': '?signature=fixtureSignature',
            'webhook': 'https://hooks.example.invalid/fixture-hook',
            'chat-id-100': int('-100' + '9' * 10),
            'keyed-chat-id': 'chat_id=999999999',
            'home-path': '/home/' + 'example-user/report',
            'github-token': 'gh' + 'p_' + 'F' * 30,
            'provider-token': 'AK' + 'IA' + 'F' * 16,
            'jwt': 'eyJ11111111.eyJ22222222.fixtureJwtValue',
            'pem': '-----BEGIN TEST PRIVATE KEY',
            'keyed-scalar': 'sample_token=fixtureScalarValue',
            'keyed-structure': 'passphrase: {"fixtureStructure": 1}',
            'keyed-open-at-eol': 'fixture_credential:\n',
            'email': 'fixtureMail' + '@example.invalid',
            'private-ip': '.'.join(('192', '168', '99', '99')),
            'internal-domain': 'fixture-box.local',
            'account-words': 'FixtureAccountWord',
        }
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory)
            (tree / 'history').mkdir()
            (tree / 'state').mkdir()
            record = {'kind': 'landing', plants['account-words']: '[redacted]'}
            (tree / 'history' / 'day.jsonl').write_text(json.dumps(record) + '\nnon-JSON line\n', encoding='utf-8')
            state = [value for name, value in plants.items() if name not in ('account-words', 'internal-domain')]
            (tree / 'state' / plants['internal-domain']).write_text(json.dumps(state), encoding='utf-8')
            output = self.run_scan(tree, words=r'\bfixtureaccountword\b')

        self.assertTrue(all(str(value).rstrip() not in output for value in plants.values()),
                        'scanner printed a planted value')
        self.assertEqual(output.splitlines(), [
            'files=2 history_records=1 unparsed_lines=1',
            *('class %-20s %d' % (name, 1 if name == 'internal-domain' else 2) for name in plants),
            'redacted: whole-field=1 (history records 1) marker-inside-text=0',
        ])


if __name__ == '__main__':
    unittest.main()
