"""Launch arguments and HTTP transport for the Mac sampler."""

import argparse
import json
import subprocess


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Send Mac samples to the Machines dashboard.")
    parser.add_argument("host_id", nargs="?", metavar="HOST_ID", help="Machine ID from the dashboard config")
    parser.add_argument("targets", nargs="*", metavar="PUSH_URL", help="Dashboard push URLs in fallback order")
    parser.add_argument("--probe-url", help="HTTP URL for the internet reachability probe")
    parser.add_argument("--test", action="store_true", help="Print one sample locally and exit")
    args = parser.parse_args(argv)
    if not args.test and not (args.host_id and args.targets and args.probe_url):
        parser.error("HOST_ID, at least one PUSH_URL, and --probe-url are required")
    return args


def post(payload, targets):
    # Use system curl because macOS local network privacy can block launchd-started Python.
    data = json.dumps(payload).encode()
    for index, url in enumerate(targets):
        response = subprocess.run(
            ["/usr/bin/curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "2",
             "-H", "Content-Type: application/json", "--data-binary", "@-", url],
            input=data, capture_output=True,
        )
        if response.stdout.strip() == b"204":
            if index:
                targets.insert(0, targets.pop(index))
            return
