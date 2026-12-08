"""PR-gate test selection: a changed path must select the tests that name it, however the test spells it."""
import posixpath
import unittest

import gate_tests
import reach

HELPER_SPELLINGS = (
    ('web/helper.js', "const helper = require('./helper');"),
    ('web/helper.js', "import x from './helper';"),
    ('web/helper.mjs', "import x from './helper';"),
    ('web/helper.cjs', "require('./helper')"),
    ('web/helper.json', "require('./helper')"),
    ('web/dir/index.js', "import('./dir')"),
    ('web/dir/index.mjs', "import('./dir/')"),
    ('web/dir/index.cjs', "require('./dir')"),
    ('web/dir/index.json', "require('./dir')"),
    ('web/up.js', "require('../web/up')"),
    ('index.js', "require('..')"),
    ('web/helper.js', "require('./helper.js')"),
)


class NodeSpecifiers(unittest.TestCase):
    def test_an_extensionless_specifier_selects_the_file_node_resolves(self):
        for changed, line in HELPER_SPELLINGS:
            with self.subTest(changed=changed, line=line):
                files = {changed: 'x', 'web/app.test.js': line, 'web/other.js': 'y'}
                got = reach.affected(['web/app.test.js'], [changed], files.get, files)
                self.assertEqual(got, ['web/app.test.js'])

    def test_a_specifier_does_not_select_files_node_would_not_resolve(self):
        files = {'web/helperx.js': 'x', 'web/helper.txt': 'x', 'web/dir/other.js': 'x', 'web/app.test.js': "require('./helper')"}
        for changed in ('web/helperx.js', 'web/helper.txt', 'web/dir/other.js'):
            self.assertEqual(reach.affected(['web/app.test.js'], [changed], files.get, files), [], changed)

    def test_the_candidates_are_one_ordered_total_list(self):
        self.assertEqual(reach.node_candidates('web/x'), [
            'web/x', 'web/x.js', 'web/x.mjs', 'web/x.cjs', 'web/x.json',
            'web/x/index.js', 'web/x/index.mjs', 'web/x/index.cjs', 'web/x/index.json'])


class EveryTestSpelling(unittest.TestCase):
    def test_a_change_to_a_file_the_command_names_runs_every_test_however_it_is_spelled(self):
        for spelling in ('tests/run.sh', './tests/run.sh', 'tests//run.sh', 'tests/./run.sh', 'tests/x/../run.sh'):
            with self.subTest(spelling=spelling):
                argv = ('/bin/sh', spelling, '{files}')
                self.assertEqual(gate_tests.every_test(['tests/run.sh'], argv),
                                 'it changes the test command (tests/run.sh)')

    def test_an_unrelated_or_sibling_path_does_not(self):
        argv = ('/bin/sh', './tests/run.sh', '{files}')
        self.assertEqual(gate_tests.every_test(['tests/run.sh.bak', 'docs/run.sh'], argv), '')
        self.assertEqual(posixpath.normpath('./tests/run.sh'), 'tests/run.sh')


if __name__ == '__main__':
    unittest.main()
