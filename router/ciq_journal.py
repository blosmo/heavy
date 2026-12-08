"""Read the bounded CIQ journal in append order across rolls."""

from contextlib import ExitStack
import gzip
import json
import os
from pathlib import Path
import re


def identity(info):
    return info.st_dev, info.st_ino


def file_identity(path):
    try:
        return identity(path.stat())
    except FileNotFoundError:
        return None


def archives(path, since):
    pattern = re.compile(re.escape(path.name) + r"\.([0-9]{19})(\.gz)?")
    found = {}
    try:
        for file in path.parent.iterdir():
            match = pattern.fullmatch(file.name)
            if match and int(match[1]) >= since * 10**9:
                stamp = match[1]
                if stamp not in found or match[2]:
                    found[stamp] = file
    except FileNotFoundError:
        pass
    return [found[stamp] for stamp in sorted(found)]


def open_archive(path):
    if path.suffix != ".gz":
        try:
            return path.open("rb")
        except FileNotFoundError:
            path = path.with_suffix(path.suffix + ".gz")
    return gzip.open(path, "rb")


class Journal:
    def __init__(self, path, *, accept=None, required=False):
        self.path = Path(path)
        self.accept = accept
        self.required = required
        self.chunks = {}
        self.since = float("inf")

    def update(self, since):
        names = self.path.with_suffix(self.path.suffix + ".1"), self.path
        chunks = {}
        with ExitStack() as files:
            while True:
                before = [file_identity(path) for path in names]
                pinned = []
                for path in names:
                    try:
                        pinned.append(files.enter_context(path.open("rb")))
                    except FileNotFoundError:
                        pinned.append(None)
                segments = archives(self.path, since)
                opened = [identity(os.fstat(stream.fileno())) if stream else None for stream in pinned]
                if before == opened == [file_identity(path) for path in names]:
                    break
                files.close()
            legacy, active = pinned
            if legacy:
                self.read(legacy, since, chunks)
            for segment in segments:
                try:
                    stream = open_archive(segment)
                except FileNotFoundError:
                    continue
                with stream:
                    self.read(stream, since, chunks)
            if active:
                self.read(active, since, chunks)
        if self.required and not chunks:
            raise FileNotFoundError(self.path)
        self.chunks, self.since = chunks, since
        return [entry for _, rows in chunks.values() for entry in rows]

    def read(self, stream, since, chunks):
        info = os.fstat(stream.fileno())
        key = identity(info)
        if key in chunks:
            return
        offset, rows = self.chunks.get(key, (0, ())) if since >= self.since else (0, ())
        compressed = isinstance(stream, gzip.GzipFile)
        if not compressed and offset > info.st_size:
            offset, rows = 0, ()
        rows = [entry for entry in rows if entry[0] >= since]
        if not compressed or not offset:
            stream.seek(offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                at = row.get("t") if isinstance(row, dict) else None
                if type(at) in (int, float) and at >= since and (self.accept is None or self.accept(row)):
                    rows.append((at, row))
        chunks[key] = offset, rows
