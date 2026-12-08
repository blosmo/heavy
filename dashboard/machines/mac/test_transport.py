import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from transport import parse_args, post


class MacTransportTest(unittest.TestCase):
    def test_launch_arguments_preserve_target_order(self):
        urls = ["http://[fe80::1%25en1]:3001/push", "http://receiver.example.net:3001/push"]
        args = parse_args(["--probe-url", "https://example.net/", "host", *urls])
        self.assertEqual((args.host_id, args.targets, args.probe_url), ("host", urls, "https://example.net/"))

    def test_production_requires_all_launch_settings(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            parse_args(["host"])
        self.assertEqual(error.exception.code, 2)
        self.assertTrue(parse_args(["--test"]).test)

    def test_post_uses_the_successful_fallback_first_on_next_sample(self):
        primary = "http://primary.example.net:3001/push"
        fallback = "http://fallback.example.net:3001/push"
        targets = [primary, fallback]
        payload = {"id": "host", "now": {"cpu": 42}}
        results = [subprocess.CompletedProcess([], 0, stdout=code) for code in (b"503", b"204", b"204")]
        with patch("transport.subprocess.run", side_effect=results) as curl:
            post(payload, targets)
            post(payload, targets)

        self.assertEqual([call.args[0][-1] for call in curl.call_args_list], [primary, fallback, fallback])
        args = curl.call_args.args[0]
        self.assertEqual(args[0], "/usr/bin/curl")
        self.assertIn("Content-Type: application/json", args)
        self.assertIn("@-", args)
        self.assertEqual(json.loads(curl.call_args.kwargs["input"]), payload)


if __name__ == "__main__":
    unittest.main()
