"""Receive durable, versioned proof snapshots for one heavy attempt."""

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile


CHUNK_BYTES = 4 * 1024 * 1024
STREAM_LIMIT_BYTES = 64 * 1024 * 1024
STREAM_LIMIT_FILES = 128


class ProofProtocolError(RuntimeError):
    pass


class ProofUnavailable(ProofProtocolError):
    pass


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_json(path, value):
    directory = os.path.dirname(path)
    fd, temporary = tempfile.mkstemp(prefix=".manifest-", dir=directory)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, sort_keys=True, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _fsync_dir(directory)


def _safe_path(path):
    if not isinstance(path, str) or not path or path.startswith("/") or "\x00" in path:
        raise ProofProtocolError("invalid proof path")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ProofProtocolError("invalid proof path")
    return parts


def _metadata(entry):
    if not isinstance(entry, dict):
        raise ProofProtocolError("invalid proof metadata")
    path, size, version = entry.get("path"), entry.get("size"), entry.get("version")
    _safe_path(path)
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or version is None:
        raise ProofProtocolError("invalid proof version or size")
    try:
        json.dumps(version, sort_keys=True)
    except (TypeError, ValueError) as error:
        raise ProofProtocolError("invalid proof version") from error
    return {"path": path, "size": size, "version": version}


def _hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(CHUNK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


class ProofReceiver:
    """Pull verified chunks via callbacks. Each instance owns one attempt directory.

    list_files() returns {files: [metadata], complete: bool}. read_chunk(path,
    version, offset, length) returns the corresponding checksummed frame. A
    later request at the next offset acknowledges a chunk after its fsync.
    Call sync() periodically. Call finish() after the job exits until it returns
    True. An exception leaves received data intact for the next receiver.
    """

    def __init__(self, directory, list_files, read_chunk, files_dir=None):
        self.directory = os.path.abspath(directory)
        self.list_files = list_files
        self.read_chunk = read_chunk
        self.partials = {}
        self.files_dir = os.path.abspath(files_dir) if files_dir is not None else os.path.join(self.directory, "files")
        self.parts_dir = os.path.join(self.directory, "parts")
        self.blobs_dir = os.path.join(self.directory, "blobs")
        for path in (self.directory, self.files_dir, self.parts_dir, self.blobs_dir):
            os.makedirs(path, mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                raise ProofProtocolError("unsafe receiver directory")
        self.manifest_path = os.path.join(self.directory, "manifest.json")
        try:
            with open(self.manifest_path) as source:
                self.manifest = json.load(source)
        except FileNotFoundError:
            self.manifest = {"schema": 1, "complete": False, "files": {}, "snapshots": []}
        if self.manifest.get("schema") != 1:
            raise ProofProtocolError("unsupported manifest schema")

    def _inventory(self):
        result = self.list_files()
        if not isinstance(result, dict) or result.get("error") or not isinstance(result.get("complete"), bool):
            raise ProofProtocolError("invalid proof listing")
        if not isinstance(result.get("files"), list):
            raise ProofProtocolError("invalid proof listing")
        missing = result.get("missing_pulls", [])
        if not isinstance(missing, list) or not all(isinstance(path, str) for path in missing):
            raise ProofProtocolError("invalid missing proof paths")
        directories = result.get("directories", [])
        if not isinstance(directories, list) or len(directories) > 512:
            raise ProofProtocolError("invalid proof directories")
        for directory in directories:
            _safe_path(directory)
        self.manifest["directories"] = sorted(set(directories))
        fallback = result.get("fallback", [])
        if not isinstance(fallback, list):
            raise ProofProtocolError("invalid proof fallback")
        self.manifest["fallback_paths"] = fallback
        entries = [_metadata(row) for row in result["files"]]
        if len({e["path"] for e in entries}) != len(entries):
            raise ProofProtocolError("duplicate proof path")
        return sorted(entries, key=lambda e: e["path"]), result["complete"], missing

    def _paths(self, entry):
        key = hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return os.path.join(self.parts_dir, key + ".part"), os.path.join(self.parts_dir, key + ".json")

    def _partial(self, entry):
        part, journal = self._paths(entry)
        cached = self.partials.get(part)
        if cached and os.path.isfile(part) and os.path.getsize(part) == cached[1]:
            return part, journal, cached[0], cached[1]
        try:
            with open(journal) as source:
                saved = json.load(source)
        except FileNotFoundError:
            saved = {"entry": entry, "chunks": []}
        if saved.get("entry") != entry or not isinstance(saved.get("chunks"), list):
            raise ProofProtocolError("invalid partial journal")
        offset = 0
        with open(part, "a+b") as stream:
            stream.seek(0)
            for chunk in saved["chunks"]:
                length = chunk.get("length")
                if not isinstance(length, int) or length <= 0 or length > CHUNK_BYTES:
                    raise ProofProtocolError("invalid partial chunk")
                data = stream.read(length)
                if len(data) != length or hashlib.sha256(data).hexdigest() != chunk.get("sha256"):
                    raise ProofProtocolError("partial chunk checksum mismatch")
                offset += length
            if offset > entry["size"]:
                raise ProofProtocolError("partial exceeds snapshot size")
            stream.truncate(offset)
            stream.flush()
            os.fsync(stream.fileno())
        self.partials[part] = (saved, offset)
        return part, journal, saved, offset

    def _receive(self, entry):
        part, journal = self._paths(entry)
        try:
            with open(journal) as source:
                previous = json.load(source)
            digest = previous.get("complete_sha256")
            blob = os.path.join(self.blobs_dir, digest) if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) else None
            if (previous.get("entry") == entry and blob and os.path.isfile(blob)
                    and os.path.getsize(blob) == entry["size"] and _hash_file(blob) == digest):
                self._commit(entry, blob, digest)
                return True
        except FileNotFoundError:
            pass
        part, journal, saved, offset = self._partial(entry)
        if offset < entry["size"]:
            response = self.read_chunk(entry["path"], entry["version"], offset, CHUNK_BYTES)
            if isinstance(response, dict) and response.get("error") in ("proof_unavailable", "version_changed"):
                raise ProofUnavailable("proof changed or is unavailable")
            if not isinstance(response, dict) or response.get("error"):
                raise ProofProtocolError("proof read failed or version changed")
            try:
                data = base64.b64decode(response["data"], validate=True)
            except (KeyError, ValueError, TypeError) as error:
                raise ProofProtocolError("invalid proof frame") from error
            if (response.get("path") != entry["path"] or response.get("version") != entry["version"]
                    or response.get("size") != entry["size"] or response.get("offset") != offset
                    or response.get("next_offset") != offset + len(data)
                    or not data or len(data) > CHUNK_BYTES or offset + len(data) > entry["size"]
                    or hashlib.sha256(data).hexdigest() != response.get("sha256")):
                raise ProofProtocolError("proof frame failed validation")
            with open(part, "ab") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            saved["chunks"].append({"length": len(data), "sha256": response["sha256"]})
            _atomic_json(journal, saved)
            offset += len(data)
            self.partials[part] = (saved, offset)
        if offset != entry["size"]:
            return False
        digest = _hash_file(part)
        blob = os.path.join(self.blobs_dir, digest)
        saved["complete_sha256"] = digest
        _atomic_json(journal, saved)
        os.replace(part, blob)
        self.partials.pop(part, None)
        _fsync_dir(self.blobs_dir)
        self._commit(entry, blob, digest)
        return True

    def _commit(self, entry, blob, digest):
        self._publish(blob, entry["path"])
        record = dict(entry, sha256=digest)
        self.manifest["files"][entry["path"]] = record
        if record not in self.manifest["snapshots"]:
            self.manifest["snapshots"].append(record)
        self.manifest["complete"] = False
        _atomic_json(self.manifest_path, self.manifest)

    def _publish(self, blob, path):
        parts = _safe_path(path)
        parent = self.files_dir
        for component in parts[:-1]:
            parent = os.path.join(parent, component)
            try:
                os.mkdir(parent, 0o700)
            except FileExistsError:
                pass
            if not stat.S_ISDIR(os.lstat(parent).st_mode):
                raise ProofProtocolError("unsafe proof directory")
        target = os.path.join(parent, parts[-1])
        if os.path.islink(target):
            raise ProofProtocolError("unsafe proof target")
        fd, temporary = tempfile.mkstemp(prefix=".proof-", dir=parent)
        with os.fdopen(fd, "wb") as dest, open(blob, "rb") as source:
            shutil.copyfileobj(source, dest, CHUNK_BYTES)
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(temporary, target)
        _fsync_dir(parent)

    def _is_received(self, entry):
        saved = self.manifest["files"].get(entry["path"])
        parts = _safe_path(entry["path"])
        target = self.files_dir
        for component in parts:
            target = os.path.join(target, component)
            if os.path.islink(target):
                raise ProofProtocolError("unsafe proof target")
        return bool(saved and all(saved.get(k) == entry[k] for k in ("path", "size", "version"))
                    and os.path.isfile(target))

    def sync(self):
        if self.manifest.get("complete"):
            self.manifest["complete"] = False
            _atomic_json(self.manifest_path, self.manifest)
        entries, complete, missing = self._inventory()
        self.manifest["missing_pulls"] = missing
        if not complete or len(entries) > STREAM_LIMIT_FILES:
            self.manifest["fallback"] = "listing limit"
            _atomic_json(self.manifest_path, self.manifest)
            return 1
        used = 0
        for base in (self.directory, self.files_dir):
            for parent, _, files in os.walk(base):
                for filename in files:
                    try:
                        used += os.lstat(os.path.join(parent, filename)).st_size
                    except OSError:
                        pass
        for entry in entries:
            if not self._is_received(entry):
                if used + entry["size"] * 3 > STREAM_LIMIT_BYTES:
                    self.manifest["fallback"] = "byte limit"
                    _atomic_json(self.manifest_path, self.manifest)
                    return 1
                used += entry["size"] * 3
                try:
                    self._receive(entry)
                except ProofUnavailable:
                    continue
        _atomic_json(self.manifest_path, self.manifest)
        return sum(not self._is_received(entry) for entry in entries) + int(not complete)

    def finish(self):
        if self.sync():
            return False
        entries, complete, missing = self._inventory()
        if not complete or any(not self._is_received(entry) for entry in entries):
            self.manifest["missing_pulls"] = missing
            _atomic_json(self.manifest_path, self.manifest)
            return False
        for entry in entries:
            target = os.path.join(self.files_dir, *_safe_path(entry["path"]))
            if _hash_file(target) != self.manifest["files"][entry["path"]]["sha256"]:
                raise ProofProtocolError("published proof checksum mismatch")
        self.manifest["final_files"] = [e["path"] for e in entries]
        self.manifest["missing_pulls"] = missing
        self.manifest["complete"] = True
        _atomic_json(self.manifest_path, self.manifest)
        return True

    def statistics(self):
        chunks = []
        for name in os.listdir(self.parts_dir):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.parts_dir, name)) as source:
                    chunks.extend(json.load(source).get("chunks", []))
            except (OSError, ValueError, AttributeError):
                continue
        return {"streamed_files": len(self.manifest["snapshots"]),
                "streamed_chunks": len(chunks),
                "streamed_bytes": sum(c.get("length", 0) for c in chunks),
                "proof_complete": bool(self.manifest.get("complete") and not self.manifest.get("missing_pulls") and not self.manifest.get("fallback_paths")),
                "missing_pulls": self.manifest.get("missing_pulls", []),
                "proof_manifest": self.manifest_path}
