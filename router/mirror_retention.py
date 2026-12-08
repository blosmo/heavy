"""Verify eviction candidates against the independent source's remote refs."""
from functools import lru_cache
import json
import os
import re
import subprocess


@lru_cache(maxsize=4)
def source_objects(path):
    # Reachable objects in the source's published refs can be fetched again.
    # Avoid a lazy fetch while making a cleanup decision.
    seen = subprocess.run(
        ["git", "-C", path, "rev-list", "--objects", "--no-object-names", "--remotes=origin"],
        env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0"),
        text=True, capture_output=True, check=True, timeout=45,
    )
    objects = set(seen.stdout.splitlines())
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in objects):
        raise ValueError("invalid source object inventory")
    return objects


def verify_mirrors(backend, source_paths, min_free_gb, cap_gib, idle_s):
    candidates = backend._ssh(
        backend.remote_command("mac-mirror-candidates"),
        timeout=60,
        input=json.dumps({"keys": sorted(source_paths), "min_free_gb": min_free_gb,
                          "cap_gib": cap_gib, "min_idle_s": idle_s}),
    )
    if candidates.returncode:
        return {}
    verified = {}
    rows = json.loads(candidates.stdout)
    if not isinstance(rows, dict):
        return {}
    for key, row in rows.items():
        if key not in source_paths or not isinstance(row, dict):
            continue
        try:
            objects = source_objects(source_paths[key])
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        required = row.get("objects")
        fingerprint = row.get("fingerprint")
        if (isinstance(required, list) and required and all(isinstance(oid, str) for oid in required)
                and isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                and set(required) <= objects):
            verified[key] = fingerprint
    return verified
