"""Schema patterns are applied with re.search (engine/schemacheck.py), where `$` also matches before a final
newline. A pattern must end with `\\Z` or `(?![\\s\\S])` so that "name\\n" is rejected."""
import json
import re
import unittest

from engine import config
from engine.schemacheck import Checker

BARE_DOLLAR = re.compile(r'(?<!\\)(?:\\\\)*\$\Z')


def patterns(node, where='#'):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == 'pattern' and isinstance(value, str):
                yield where, value
            else:
                yield from patterns(value, f'{where}/{key}')
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from patterns(value, f'{where}/{index}')


class SchemaPatterns(unittest.TestCase):
    schema = json.loads(config.SCHEMA_FILE.read_text())

    def test_no_pattern_ends_in_a_bare_dollar(self):
        found = list(patterns(self.schema))
        self.assertGreater(len(found), 10)
        bad = [where + ' ' + pattern for where, pattern in found if BARE_DOLLAR.search(pattern)]
        self.assertEqual(bad, [], 'end each pattern with (?![\\s\\S]) so a trailing newline is rejected')

    def test_a_check_id_with_a_trailing_newline_is_refused(self):
        checker = Checker(self.schema)
        node = self.schema['$defs']['id']
        self.assertEqual(checker.errors('tests', node), [])
        self.assertTrue(checker.errors('tests\n', node))
        for node, good in ((self.schema['properties']['project'], 'tests'),
                           (self.schema['properties']['toolchain']['properties']['python'], '/usr/bin/python3')):
            self.assertEqual(checker.errors(good, node), [])
            self.assertTrue(checker.errors(good + '\n', node), node)
