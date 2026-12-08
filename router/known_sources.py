"""Worktree name -> source path over the whole jobs.log history, with an incremental cache.

jobs.log rotates by rename to jobs.log.1 (router/log_rotation.py). The cache names the inode and offset it read up
to, so after a rotation the scan finishes jobs.log.1 from that offset and continues in the new jobs.log.
"""
import contextlib
import json
import os

import file_checkpoint
import heavy

KNOWN_SOURCES_CACHE_VERSION = 2


def _read_known_sources_cache(path, log, log_stat):
    with contextlib.suppress(OSError, ValueError, TypeError, KeyError, RecursionError):
        with open(path, "rb") as stream:
            cache = json.load(stream)
        sources = cache["map"]
        if (type(cache["version"]) is int and cache["version"] == KNOWN_SOURCES_CACHE_VERSION
                and isinstance(sources, dict) and (cache["offset"] or not sources)
                and all(isinstance(source, str) and source and heavy.wt_name_for(source) == name
                        for name, source in sources.items())
                and file_checkpoint.resumable(log, log_stat, cache)):
            return cache
    return None


def known_sources():
    """Worktree name -> source over all of jobs.log.1 and jobs.log; the cache follows the rename to jobs.log.1."""
    path = os.path.join(heavy.DATA, "known-sources.cache")
    with contextlib.ExitStack() as files:
        logs = []
        for name in (os.fspath(heavy.LOG) + ".1", heavy.LOG):
            with contextlib.suppress(OSError):
                log = files.enter_context(open(name, "rb"))
                logs.append((log, *file_checkpoint.observe(log)))
        resume, sources, offset, cache = 0, {}, 0, None
        for index in reversed(range(len(logs))):
            cache = _read_known_sources_cache(path, *logs[index][:2])
            if cache is not None:
                resume, sources, offset = index, cache["map"], cache["offset"]
                break
        resumed_at = (resume, offset)
        ends = []
        for index, (log, _, _) in enumerate(logs[resume:], resume):
            offset = offset if index == resume else 0
            log.seek(offset)
            for line in log:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                try:
                    row = json.loads(line.decode("utf-8"))
                    source = row.get("worktree") if isinstance(row, dict) else None
                    if isinstance(source, str) and source:
                        sources[heavy.wt_name_for(source)] = source
                except (ValueError, RecursionError):
                    continue
            ends.append((index, offset))
        if ends:
            index, offset = next((end for end in reversed(ends) if end[1]), ends[-1])
            log, log_stat, seen = logs[index]
            saved = file_checkpoint.checkpoint(log, log_stat, seen, offset)
            if (index, offset) != resumed_at or cache is None or cache["stamp"] != saved["stamp"]:
                with contextlib.suppress(OSError):
                    heavy.write_json_atomic(path, dict(saved, version=KNOWN_SOURCES_CACHE_VERSION, map=sources))
    return sources
