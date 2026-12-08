"""The engine names what each problem code and each config key means."""
import re
import unittest
from pathlib import Path

from engine import config

ENGINE = Path(config.__file__).resolve().parent


def emitted_codes():
    return set(re.findall(r"problem\('(E-[A-Z]+)'", ''.join(p.read_text() for p in ENGINE.glob('*.py'))))


def undescribed(node, at=''):
    if not isinstance(node, dict):
        return []
    found = []
    for key, value in (node.get('properties') or {}).items():
        if value is not True and not (isinstance(value, dict) and value.get('description')):
            found.append(at + '/' + key)
        found += undescribed(value, at + '/' + key)
    for key in ('items', 'additionalProperties'):
        found += undescribed(node.get(key), at + '/' + key)
    for key, value in (node.get('$defs') or {}).items():
        found += undescribed(value, '#/$defs/' + key)
    for key in ('oneOf', 'anyOf', 'allOf'):
        for index, branch in enumerate(node.get(key) or []):
            found += undescribed(branch, '%s/%s/%d' % (at, key, index))
    return found


class Meanings(unittest.TestCase):
    def test_every_problem_code_is_documented(self):
        self.assertEqual(sorted(emitted_codes() ^ set(config.CODES)), [])
        self.assertTrue(all(config.CODES.values()))

    def test_every_schema_key_has_a_description(self):
        self.assertEqual(undescribed(config.SCHEMA), [])

    def test_explain_names_a_code_or_a_key(self):
        self.assertEqual(config.explain('E-BUDGET'), config.CODES['E-BUDGET'])
        seconds = config.SCHEMA['$defs']['checkBody']['properties']['seconds']['description']
        self.assertEqual(config.explain('gate.checks.seconds'), seconds)
        self.assertEqual(config.explain('/gate/checks/seconds'), seconds)
        self.assertIsNone(config.explain('gate.checks.nope'))

    def test_the_check_finds_a_key_without_a_description(self):
        schema = {'properties': {'a': {'description': 'x', 'properties': {'b': {}, 'e': True}}},
                  '$defs': {'d': {'oneOf': [{'properties': {'c': {'type': 'string'}}}]}}}
        self.assertEqual(undescribed(schema), ['/a/b', '#/$defs/d/oneOf/0/c'])


if __name__ == '__main__':
    unittest.main()
