"""heavy's config names no outside runner."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router"))
import heavy


class NoProviders(unittest.TestCase):
    """heavy's config names no outside runner: a `providers` block of a job copy or of the installed file is not a
    switch for anything (a plug is on while its service runs)."""

    def test_a_providers_block_starts_nothing(self):
        with open(heavy.__file__) as stream:
            source = stream.read()
        self.assertNotIn('"providers"', source)
        self.assertNotIn("installed_providers", source)


if __name__ == "__main__":
    unittest.main()
