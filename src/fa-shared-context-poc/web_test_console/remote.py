"""Remote mode: the same thin console behind Container Apps built-in Entra authentication (ADR-0008 §3).

Container Apps signs the user in before any request reaches this process, so there is no anonymous path.
This module only
- admits the one configured human by the platform's principal header (the API still checks oid→Team owner),
- hands the token-store access token to the unchanged Console/TokenVault checks, and
- copies every committed journal write into one leased Blob before the write returns, so a work POST is only
  sent after its intent is durable and a replaced replica can no longer write. Only the changed pieces are uploaded.
"""
from __future__ import annotations

import contextvars
import hashlib
import io
import os
import re
import signal
import sqlite3
import sys
import tarfile
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .adapter import ConsoleError, require

# Container Apps injects these after sign-in; outside callers cannot set them (official auth docs).
PRINCIPAL_HEADER = "x-ms-client-principal-id"
NAME_HEADER = "x-ms-client-principal-name"
IDP_HEADER = "x-ms-client-principal-idp"
TOKEN_HEADER = "x-ms-token-aad-access-token"
LEASE_SECONDS = 60
RENEW_SECONDS = 20
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_PLAIN_FILE_BYTES = 65536
# One journal commit changes a few 4 KB pages in different places. Measured on two dev journals, 64 KB uploads the least
# per commit once the block list, sent every time, is counted: smaller blocks make a longer list, larger ones more data.
BLOCK_BYTES = 64 * 1024
# The first write after an older version's archive uploads every block, over 400 at 27 MB; one at a time, each would wait
# for the round trip of the one before.
UPLOAD_WORKERS = 8
# Azure refuses blocks whose names differ in length from ones still waiting on the same Blob. The SDK, which older versions
# use to upload an archive over 64 MB in pieces, makes 46-character names, so ours match it: a write cut off midway then
# never blocks a whole upload. 46 hex digits are 184 bits of the hash.
BLOCK_NAME_LENGTH = 46
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

_request_token: contextvars.ContextVar[str | None] = contextvars.ContextVar("fa_console_request_token", default=None)


def public_origin(value):
    parsed = urlsplit(value)
    require(parsed.scheme == "https" and bool(parsed.hostname) and parsed.netloc == parsed.hostname
            and not (parsed.path or parsed.query or parsed.fragment), "REMOTE_CONFIGURATION_INVALID", 400)
    return value


@dataclass(frozen=True)
class RemoteBoundary:
    """Platform-authenticated single owner. Admission here is never authorization; the API still decides."""
    origin: str
    owner_oid: str

    def __post_init__(self):
        public_origin(self.origin)
        require(_UUID.fullmatch(self.owner_oid) is not None, "REMOTE_CONFIGURATION_INVALID", 400)

    @property
    def host(self):
        return urlsplit(self.origin).netloc

    def admit(self, headers):
        require(headers.get(PRINCIPAL_HEADER, "").lower() == self.owner_oid and headers.get(IDP_HEADER) == "aad",
                "REMOTE_PRINCIPAL_DENIED", 403)
        _request_token.set(headers.get(TOKEN_HEADER) or None)

    @staticmethod
    def display_name(headers):
        name = headers.get(NAME_HEADER, "")
        return name if 0 < len(name) <= 256 and name.isprintable() else "已指派的帳號"


class EasyAuthTokenProvider:
    """The current request's token-store access token; TokenVault still checks tenant, oid, audience, scope,
    client and expiry, and the API verifies the signature."""

    def __call__(self):
        token = _request_token.get()
        require(isinstance(token, str) and 0 < len(token) <= 16384, "LOGIN_REQUIRED", 401)
        return token


def _valid_name(name):
    parts = PurePosixPath(name).parts
    return (0 < len(parts) <= 4 and "/".join(parts) == name
            and all(_SEGMENT.fullmatch(part) and part not in {".", ".."} for part in parts))


def _segments(name, raw):
    """One file as tarfile writes it, cut from its own start, so a file that grows never shifts another file's blocks."""
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(raw), 0o600
    yield info.tobuf(tarfile.PAX_FORMAT)
    view = memoryview(raw)
    for start in range(0, len(raw), BLOCK_BYTES):
        yield view[start:start + BLOCK_BYTES]
    if len(raw) % tarfile.BLOCKSIZE:
        yield bytes(-len(raw) % tarfile.BLOCKSIZE)


def _end(size):
    """The end marker and padding tarfile writes after ``size`` bytes of files."""
    marker = 2 * tarfile.BLOCKSIZE
    return bytes(marker + -(size + marker) % tarfile.RECORDSIZE)


def _members(archive):
    """The archive's files, all checked before the first is read."""
    names, members = set(), archive.getmembers()
    for member in members:
        require(member.isreg() and _valid_name(member.name) and member.name not in names, "REMOTE_STATE_INVALID", 503)
        names.add(member.name)
    return members


def _terminate():
    # Uvicorn shuts down gracefully; Container Apps restarts the replica, which then restores the newest state.
    os.kill(os.getpid(), signal.SIGTERM)


def _sqlite_bytes(target):
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        return db.serialize()


@dataclass(frozen=True)
class _Saved:
    """One file as the Blob holds it. Its content stays on disk; only the names of its blocks are kept in memory."""
    blocks: tuple[str, ...]
    size: int
    sqlite: bool


def _block_name(segment):
    """Made from the content, so a name can only ever mean those bytes."""
    return hashlib.sha256(segment).hexdigest()[:BLOCK_NAME_LENGTH]


def _cut(name, raw, sqlite):
    """The file's record and its blocks by name."""
    segments = list(_segments(name, raw))
    names = tuple(map(_block_name, segments))
    return _Saved(names, sum(map(len, segments)), sqlite), dict(zip(names, segments))


class LeasedArchive:
    """One Blob holds every journal under ``root``; only the replica holding its lease can write it.

    The Blob is one tar file. A write uploads the blocks that changed, then commits the list of all blocks, so the
    Blob goes from one complete tar to the next and an older version of this module reads it as before. If a block
    write fails, that write and every later one uploads the whole tar instead, under the same lease.

    A starting replica breaks any older lease before it restores, so the older replica's next write fails
    (it cannot start another POST) and it exits; it never overwrites the newer state.
    """

    def __init__(self, blob, root, *, on_lost=_terminate, lease_factory=None):
        self.blob, self.root, self.on_lost = blob, Path(root).resolve(), on_lost
        self.lease_factory = lease_factory
        self.lock = threading.Lock()
        self.files: dict[str, _Saved] = {}
        self.known: set[str] = set()  # names of the blocks the Blob is made of
        self.by_block = True
        self.lease = None
        self.lost = False
        self.warned = False
        self._stop = threading.Event()

    def start(self, *, renew=True):
        from azure.core.exceptions import HttpResponseError, ResourceExistsError
        from azure.storage.blob import BlobLeaseClient

        factory = self.lease_factory or BlobLeaseClient
        # A leased blob refuses every write without its lease ID (412), even a create-if-missing one; an existing
        # blob is therefore never written here, so a new replica always reaches the takeover below.
        if not self.blob.exists():
            try:
                self.blob.upload_blob(_end(0), overwrite=False)
            except ResourceExistsError:
                pass
            except HttpResponseError as error:
                if error.status_code != 412:
                    raise
        lease = factory(self.blob)
        try:
            lease.acquire(lease_duration=LEASE_SECONDS)
        except HttpResponseError as error:
            if error.status_code != 409:
                raise
            lease.break_lease(lease_break_period=0)
            lease = factory(self.blob)
            lease.acquire(lease_duration=LEASE_SECONDS)
        self.lease = lease
        with tempfile.TemporaryFile() as archive:
            self.blob.download_blob(lease=lease, max_concurrency=1).readinto(archive)
            self._restore(archive)
        try:
            self.known = {block.id for block in self.blob.get_block_list("committed", lease=lease)[0]}
        except Exception as error:
            self._stop_blocks(error)
        if renew:
            threading.Thread(target=self._renew, name="fa-console-lease", daemon=True).start()

    def _restore(self, archive):
        require(archive.seek(0, os.SEEK_END) <= MAX_ARCHIVE_BYTES, "REMOTE_STATE_INVALID", 503)
        archive.seek(0)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            with tarfile.open(fileobj=archive, mode="r:") as opened:
                for member in _members(opened):
                    target = self.root / member.name
                    require(not target.exists(), "REMOTE_STATE_INVALID", 503)
                    raw = opened.extractfile(member).read()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(raw)
                    self.files[member.name] = _cut(member.name, raw, raw.startswith(b"SQLite format 3\0"))[0]
        except tarfile.TarError:
            raise ConsoleError("REMOTE_STATE_INVALID", 503) from None

    def contains(self, path):
        try:
            return _valid_name(Path(path).resolve().relative_to(self.root).as_posix())
        except ValueError:
            return False

    def persist(self, path):
        """Called after a journal commit; raising stops the caller before any further POST."""
        self._keep(path, _sqlite_bytes, sqlite=True)

    def persist_file(self, path):
        """A small plain file (a new Agent's connection) kept with the journals; same lease rule.

        The file is checked before the lease is used: a refused file is a local error and never stops the replica.
        """
        source = Path(path)
        try:
            raw = (source.read_bytes() if source.is_file() and not source.is_symlink()
                   and source.stat().st_size <= MAX_PLAIN_FILE_BYTES else None)
        except OSError:
            raw = None
        require(raw is not None and len(raw) <= MAX_PLAIN_FILE_BYTES, "REMOTE_STATE_UNAVAILABLE", 503)
        self._keep(path, lambda _target: raw, sqlite=False)

    def _keep(self, path, read, *, sqlite):
        require(self.contains(path), "REMOTE_STATE_UNAVAILABLE", 503)
        target = Path(path).resolve()
        name = target.relative_to(self.root).as_posix()
        with self.lock:
            require(not self.lost, "REMOTE_STATE_UNAVAILABLE", 503)
            try:
                self._upload(name, read(target), sqlite)
            except ConsoleError:
                raise
            except Exception:
                self._lose()
                raise ConsoleError("REMOTE_STATE_UNAVAILABLE", 503) from None

    def _upload(self, name, raw, sqlite):
        if self.by_block:
            try:
                return self._upload_blocks(name, raw, sqlite)
            except ConsoleError:
                raise
            except Exception as error:
                if getattr(error, "status_code", None) == 412:  # the lease is gone, so a whole upload is refused too
                    raise
                self._stop_blocks(error)
        self._upload_whole(name, raw, sqlite)

    def _stop_blocks(self, error):
        self.by_block = False
        print("REMOTE_STATE_WHOLE_UPLOADS: a block request failed "
              f"({type(error).__name__} {getattr(error, 'status_code', None)}); every write uploads the whole archive "
              "until this replica restarts", file=sys.stderr)

    def _read(self, name):
        target = self.root / name
        return _sqlite_bytes(target) if self.files[name].sqlite else target.read_bytes()

    def _check_size(self, files):
        """Called with what is about to be uploaded: another journal may have grown on disk since it was last saved."""
        size = sum(saved.size for saved in files.values())
        size += len(_end(size))
        # Restore refuses an archive over MAX_ARCHIVE_BYTES, so one is never written. The lease is still ours: this is a
        # local refusal (reads keep working), not a takeover, so the replica is not stopped.
        require(size <= MAX_ARCHIVE_BYTES, "REMOTE_STATE_FULL", 503)
        if size > MAX_ARCHIVE_BYTES // 2 and not self.warned:
            self.warned = True
            print(f"REMOTE_STATE_NEAR_LIMIT: archive {size} of {MAX_ARCHIVE_BYTES} bytes", file=sys.stderr)

    def _upload_blocks(self, name, raw, sqlite):
        from azure.storage.blob import BlobBlock

        def stage(piece):
            self.blob.stage_block(piece[0], bytes(piece[1]), lease=self.lease)

        files = dict(self.files)
        with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
            def send(pieces):
                list(pool.map(stage, [piece for piece in pieces.items() if piece[0] not in self.known]))

            for kept in {*files, name}:
                if kept == name:
                    files[kept], pieces = _cut(kept, raw, sqlite)
                elif self.known.issuperset(files[kept].blocks):
                    continue
                else:  # an older version wrote the Blob whole, so it has no named blocks yet
                    files[kept], pieces = _cut(kept, self._read(kept), files[kept].sqlite)
                self._check_size(files)
                send(pieces)
            end = _end(sum(saved.size for saved in files.values()))
            last = _block_name(end)
            send({last: end})
        blocks = [block for kept in sorted(files) for block in files[kept].blocks] + [last]
        self.blob.commit_block_list([BlobBlock(block) for block in blocks], lease=self.lease)
        self.files, self.known = files, set(blocks)

    def _upload_whole(self, name, raw, sqlite):
        files = dict(self.files)
        with tempfile.TemporaryFile() as archive:
            for kept in sorted({*files, name}):
                content = raw if kept == name else self._read(kept)
                files[kept] = _cut(kept, content, sqlite if kept == name else files[kept].sqlite)[0]
                archive.writelines(_segments(kept, content))
            archive.write(_end(archive.tell()))
            self._check_size(files)
            size = archive.tell()
            archive.seek(0)
            self.blob.upload_blob(archive, length=size, overwrite=True, lease=self.lease)
        self.files = files

    def _lose(self):
        if not self.lost:
            self.lost = True
            self.on_lost()

    def _renew(self):
        while not self._stop.wait(RENEW_SECONDS):
            try:
                self.lease.renew()
            except Exception:
                with self.lock:
                    self._lose()
                return

    def release(self):
        self._stop.set()
        with self.lock:
            if self.lease is not None and not self.lost:
                try:
                    self.lease.release()
                except Exception:
                    pass
            self.lost = True


def remote_bundle(agents, client_id, *, config_dir="/config", state_dir="/data/state"):
    """Offline rewrite of a reviewed local Agent manifest for ``serve-remote``.

    Only the delegated client (the remote Entra app, never the Azure CLI) and the container paths change; every
    hash is recomputed from the new bytes, so the remote process pins exactly what the operator deployed.
    """
    from .adapter import canonical, parse_config, sha
    from .agent_connections import read_connection
    from .instructions import InstructionConnection

    require(_UUID.fullmatch(client_id) is not None, "REMOTE_CONFIGURATION_INVALID", 400)
    files, entries = {}, []
    for entry in agents.agents:
        config, connection = read_connection(entry)
        default = entry.agent_id == agents.default_agent_id
        stem = "console" if default else "agent-" + sha(entry.agent_id.encode())[:16]
        remote = parse_config(canonical({**config.model_dump(mode="json"), "client_id": client_id}))
        config_raw = canonical(remote.model_dump(mode="json"))
        connection_raw = canonical(InstructionConnection.model_validate(
            {**connection.model_dump(mode="json"), "configuration_sha256": remote.sha256}).model_dump(mode="json"))
        instructions_name = ("instructions" if default else stem + "-instructions") + ".json"
        files[stem + ".json"], files[instructions_name] = config_raw, connection_raw
        entries.append({
            "agent_id": entry.agent_id, "config_path": f"{config_dir}/{stem}.json", "config_sha256": sha(config_raw),
            "journal_path": f"{state_dir}/console.sqlite3" if default else f"{state_dir}/agents/{stem}.sqlite3",
            "instructions_path": f"{config_dir}/{instructions_name}", "instructions_sha256": sha(connection_raw)})
    files["agents.json"] = canonical({"schema_version": "fa-console-agents-v1",
                                      "default_agent_id": agents.default_agent_id, "agents": entries})
    return files
