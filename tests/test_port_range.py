"""each heavy job on a mini gets its own port range (HEAVY_PORT_BASE, HEAVY_PORT_COUNT)."""
import os
import socket
import sys
import tempfile
import unittest

# This file is in tests/ and not in router/: deploy.py refuses a new file in a managed section after enrollment.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "router", "remote"))
import cr_remote


class PortRange(unittest.TestCase):
    def setUp(self):
        self.base, self.locks = cr_remote.BASE, list(cr_remote._PORT_LOCKS)
        self.temp = tempfile.TemporaryDirectory(prefix="ports-test-")
        cr_remote.BASE = self.temp.name
        del cr_remote._PORT_LOCKS[:]

    def tearDown(self):
        for handle in cr_remote._PORT_LOCKS:
            handle.close()
        cr_remote.BASE = self.base
        cr_remote._PORT_LOCKS[:] = self.locks
        self.temp.cleanup()

    def test_two_jobs_get_two_ranges_and_an_ended_job_gives_its_range_back(self):
        first = cr_remote.job_port_range(first=23000, last=23200)
        second = cr_remote.job_port_range(first=23000, last=23200)
        self.assertEqual(first[1], 20)
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[0] % 20, 0)
        cr_remote._PORT_LOCKS[0].close()                      # the first runner ends
        del cr_remote._PORT_LOCKS[0]
        self.assertEqual(cr_remote.job_port_range(first=23000, last=23200)[0], first[0])

    def test_a_range_with_a_port_in_use_is_left_out(self):
        busy = socket.socket()
        busy.bind(("127.0.0.1", 23405))
        try:
            got = cr_remote.job_port_range(first=23400, last=23460)
            self.assertEqual(got[0], 23420)
        finally:
            busy.close()

    def test_no_free_range_gives_none(self):
        self.assertIsNotNone(cr_remote.job_port_range(first=23600, last=23620))
        self.assertIsNone(cr_remote.job_port_range(first=23600, last=23620))


if __name__ == "__main__":
    unittest.main()
