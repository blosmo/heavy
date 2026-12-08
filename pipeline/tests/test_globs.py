import unittest

from engine import globs


class Globs(unittest.TestCase):
    def test_forms(self):
        cases = [
            ('src/**', 'src/a/b.ts', True),
            ('src/**', 'srcx/a.ts', False),
            ('src/**/*.ts', 'src/a.ts', True),
            ('src/**/*.ts', 'src/a/b/c.ts', True),
            ('src/*.ts', 'src/a/b.ts', False),
            ('**/*.md', 'README.md', True),
            ('**/*.md', 'docs/a/b.md', True),
            ('scripts/build-*', 'scripts/build-lobby.mjs', True),
            ('test/golden/', 'test/golden/a/b.json', True),
            ('test/golden/', 'test/goldenx', False),
            ('src/**/*{economy,auth}*', 'src/game/auth-flow.ts', True),
            ('src/**/*{economy,auth}*', 'src/game/flow.ts', False),
            ('a?.json', 'ab.json', True),
            ('[ab].json', 'b.json', True),
        ]
        for glob, path, want in cases:
            self.assertEqual(globs.matches([glob], path), want, (glob, path))

    def test_errors(self):
        for bad in ('/abs/**', '', 'a{b', 'a}b', '[ab'):
            with self.assertRaises(globs.GlobError, msg=bad):
                globs.compile_glob(bad)

    def test_rule_fragment(self):
        self.assertEqual(globs.split_rule('wrangler.toml#migrations,durable_objects'),
                         ('wrangler.toml', ['migrations', 'durable_objects']))
        self.assertEqual(globs.split_rule('db/**'), ('db/**', []))


if __name__ == '__main__':
    unittest.main()
