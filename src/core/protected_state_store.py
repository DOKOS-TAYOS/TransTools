"""Durable, isolated protected profile-state storage.

Explicit stage storage, not a default application profile. All writes are
ciphertext; a wrapped key and the authenticated state share one versioned file.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import struct
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from core.active_profile_crypto import (
    MAX_PLAINTEXT_BYTES,
    MAX_WRAPPED_KEY_BYTES,
    generate_profile_key,
    open_profile_data,
    seal_profile_data,
)
from utils import DataStoreError

_MAGIC = b"TTPS\x01"
_PREFIX = struct.Struct(">5s16sI")
_MAX_CONTAINER = _PREFIX.size + MAX_WRAPPED_KEY_BYTES + MAX_PLAINTEXT_BYTES + 64
_LOCK_SECONDS = 2.0


class ProfileKeyProtector(Protocol):
    """Platform-specific key protection, explicitly provided by the caller."""

    def wrap(self, key: bytes) -> bytes: ...

    def unwrap(self, wrapped: bytes) -> bytes: ...


@dataclass(frozen=True)
class ProtectedSnapshot:
    """Decrypted in-memory state and its opaque compare-and-swap revision."""

    profile_id: UUID
    revision: str
    state: dict[str, Any]


@dataclass(frozen=True)
class AudioObjectInfo:
    """Authenticated in-memory inventory row; no recorded audio content."""

    object_id: UUID
    byte_count: int
    sha256: str


def _revision(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _serialize(state: dict[str, Any]) -> bytes:
    if not isinstance(state, dict):
        raise DataStoreError("Protected state must be a JSON object.")
    try:
        # Never deliberately convert unsupported values into text.
        return json.dumps(state, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise DataStoreError("Protected state could not be serialized.") from exc


def _reject_constant(_value: str) -> None:
    raise ValueError("Non-finite JSON constant")


def _deserialize(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
        if not isinstance(value, dict):
            raise ValueError("Expected object")
        return value
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise DataStoreError("Invalid authenticated profile state.") from exc


def _container(profile_id: UUID, wrapped: bytes, envelope: bytes) -> bytes:
    if not 0 < len(wrapped) <= MAX_WRAPPED_KEY_BYTES:
        raise DataStoreError("Invalid wrapped profile key.")
    return _PREFIX.pack(_MAGIC, profile_id.bytes, len(wrapped)) + wrapped + envelope


def _split(data: bytes) -> tuple[UUID, bytes, bytes]:
    if not _PREFIX.size < len(data) <= _MAX_CONTAINER:
        raise DataStoreError("Invalid or oversized protected profile container.")
    magic, identity, wrapped_size = _PREFIX.unpack_from(data)
    if magic != _MAGIC or not 0 < wrapped_size <= MAX_WRAPPED_KEY_BYTES:
        raise DataStoreError("Unrecognized protected profile container.")
    offset = _PREFIX.size + wrapped_size
    if offset >= len(data):
        raise DataStoreError("Incomplete protected profile container.")
    return UUID(bytes=identity), data[_PREFIX.size:offset], data[offset:]


def _path_status(path: Path) -> os.stat_result | None:
    """Distinguish a missing entry from inaccessible metadata, without following links."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise DataStoreError("Protected path could not be inspected.") from None


def _path_present(path: Path) -> bool:
    """True even for dangling links; non-absence errors must stop the operation."""
    return _path_status(path) is not None


def _check_path(path: Path) -> None:
    """Do not intentionally follow a symlink, junction or non-file state path."""
    info = _path_status(path)
    if info is not None and (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise DataStoreError("Unsafe protected profile path.")


@contextmanager
def _exclusive_lock(path: Path, *, create: bool = True) -> Iterator[None]:
    """Cooperative OS lock with bounded wait; lock file is never removed.

    File locks are released by the OS on process exit. Do not use existence of
    the non-sensitive lock file as a lock, or delete it after release. An
    existing-only inspection must not create missing historical lock evidence.
    """
    _check_path(path)
    try:
        fd = os.open(path, os.O_RDWR | (os.O_CREAT if create else 0), 0o600)
    except OSError as exc:
        raise DataStoreError("Protected profile lock could not be opened.") from exc
    locked = False
    try:
        deadline = time.monotonic() + _LOCK_SECONDS
        while not locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise DataStoreError("Protected profile is locked; retry later.") from exc
                time.sleep(0.05)
        yield
    finally:
        # Closing the descriptor releases the native lock, even on failure.
        os.close(fd)


def _write_ciphertext(path: Path, content: bytes, *, create: bool) -> None:
    """Flush ciphertext to a sibling temporary file and publish atomically.

    Initial publication uses a hard link to avoid overwriting an existing file,
    even if a non-cooperating process creates it. Unsupported filesystems fail
    closed. Subsequent replacement requires the cooperative lock/revision check.
    """
    temp: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".tt-state-", suffix=".tmp", dir=path.parent)
        temp = Path(tmp_name)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            os.link(temp, path)
        else:
            os.replace(temp, path)
    except OSError as exc:
        raise DataStoreError("Protected profile write failed; preserve existing data.") from exc
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                # Any leftover temporary file contains authenticated ciphertext only.
                pass


def publish_new_ciphertext(path: Path, content: bytes) -> None:
    """Flush and atomically publish an explicitly absent encrypted file."""
    _check_path(path)
    if _path_present(path):
        raise DataStoreError("Protected destination already exists; refusing to overwrite.")
    _write_ciphertext(path, content, create=True)


class ProtectedStateStore:
    """Explicit create/load/save; no implicit bootstrapping or replacement key."""

    def __init__(self, path: Path, protector: ProfileKeyProtector) -> None:
        self.path = path.absolute()
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.protector = protector

    def _read(self) -> bytes:
        _check_path(self.path)
        try:
            with self.path.open("rb") as stream:
                data = stream.read(_MAX_CONTAINER + 1)
        except OSError as exc:
            raise DataStoreError(
                "Protected profile could not be read; recover from backup."
            ) from exc
        if len(data) > _MAX_CONTAINER:
            raise DataStoreError("Protected profile exceeds the supported size.")
        return data

    def _open(self, data: bytes) -> tuple[ProtectedSnapshot, bytes, bytes]:
        identity, wrapped, envelope = _split(data)
        key = self.protector.unwrap(wrapped)
        plain = open_profile_data(key, envelope, purpose="state", object_id=identity)
        return ProtectedSnapshot(identity, _revision(data), _deserialize(plain)), key, wrapped

    def create(self, state: dict[str, Any]) -> ProtectedSnapshot:
        """Create a new state only at an explicitly chosen absent path."""
        # Parent creation is a separate caller decision, not a recovery action.
        with _exclusive_lock(self.lock_path):
            _check_path(self.path)
            if _path_present(self.path):
                raise DataStoreError("Protected profile already exists; refusing to overwrite.")
            snapshot, data = self._prepare_create(state)
            _write_ciphertext(self.path, data, create=True)
            return snapshot

    def _prepare_create(self, state: dict[str, Any]) -> tuple[ProtectedSnapshot, bytes]:
        """Prepare and verify a new independent encrypted state without publishing."""
        identity = uuid4()
        plain = _serialize(state)
        key = generate_profile_key()
        wrapped = self.protector.wrap(key)
        envelope = seal_profile_data(key, plain, purpose="state", object_id=identity)
        data = _container(identity, wrapped, envelope)
        snapshot, _, _ = self._open(data)
        if snapshot.state != state:
            raise DataStoreError("Protected state roundtrip was not lossless.")
        return snapshot, data

    def load(self, *, existing_lock_only: bool = False) -> ProtectedSnapshot:
        """Load authentic state; optionally refuse missing prior lock evidence."""
        with _exclusive_lock(self.lock_path, create=not existing_lock_only):
            snapshot, _, _ = self._open(self._read())
            return snapshot

    def save(self, state: dict[str, Any], *, expected_revision: str) -> ProtectedSnapshot:
        """Compare-and-swap a complete state; stale writers cannot overwrite it."""
        with _exclusive_lock(self.lock_path):
            original = self._read()
            snapshot, key, wrapped = self._open(original)
            if snapshot.revision != expected_revision:
                raise DataStoreError("Protected profile changed; reload before saving.")
            updated, data = self._prepare_update(snapshot, key, wrapped, state)
            _write_ciphertext(self.path, data, create=False)
            return updated

    def _prepare_update(
        self, snapshot: ProtectedSnapshot, key: bytes, wrapped: bytes, state: dict[str, Any]
    ) -> tuple[ProtectedSnapshot, bytes]:
        envelope = seal_profile_data(
            key, _serialize(state), purpose="state", object_id=snapshot.profile_id
        )
        data = _container(snapshot.profile_id, wrapped, envelope)
        updated, _, _ = self._open(data)
        if updated.state != state:
            raise DataStoreError("Protected state roundtrip was not lossless.")
        return updated, data

    def save_with_audio(
        self,
        state: dict[str, Any],
        object_id: UUID,
        audio: bytes,
        *,
        expected_revision: str,
    ) -> ProtectedSnapshot:
        """Publish one verified immutable object and the caller's catalog/record update.

        Hold the same cooperative lock throughout. Prepare and validate both
        ciphertexts before writing. A crash between publications can leave an
        unreferenced encrypted object; the completed-stage inventory rejects it.
        Never remove an object if state publication might have succeeded.
        """
        with _exclusive_lock(self.lock_path):
            original = self._read()
            snapshot, key, wrapped = self._open(original)
            if snapshot.revision != expected_revision:
                raise DataStoreError("Protected profile changed; reload before writing audio.")
            updated, data = self._prepare_update(snapshot, key, wrapped, state)
            envelope = seal_profile_data(key, audio, purpose="audio", object_id=object_id)
            path = self._audio_path(object_id, create_dir=True)
            _write_ciphertext(path, envelope, create=True)
            try:
                # Read back the published encrypted object before making it reachable.
                with path.open("rb") as stream:
                    published = stream.read(len(envelope) + 1)
                if published != envelope or open_profile_data(
                    key, published, purpose="audio", object_id=object_id
                ) != audio:
                    raise DataStoreError("Protected audio verification failed.")
                _write_ciphertext(self.path, data, create=False)
            except Exception as exc:
                # Only roll back our own exact ciphertext and only while the
                # original state is still present. Uncertain failures remain
                # detectable as orphans; there is no silent discard on reopen.
                try:
                    if self._read() == original:
                        _check_path(path)
                        with path.open("rb") as stream:
                            unchanged = stream.read(len(envelope) + 1) == envelope
                        if unchanged:
                            path.unlink()
                except (OSError, DataStoreError):
                    pass
                raise DataStoreError(
                    "Protected recording commit failed; close and inspect the stage."
                ) from exc
            return updated

    def _audio_path(self, object_id: UUID, *, create_dir: bool) -> Path:
        # Keep each state's immutable audio objects in its own sibling directory.
        if not isinstance(object_id, UUID):
            raise DataStoreError("Invalid protected audio identity.")
        directory = self.path.with_name(self.path.name + ".audio")
        if _path_present(directory) and (
            directory.is_symlink() or directory.is_junction() or not directory.is_dir()
        ):
            raise DataStoreError("Unsafe protected audio directory.")
        try:
            if create_dir:
                directory.mkdir(mode=0o700, exist_ok=True)
            if not directory.is_dir():
                raise DataStoreError("Protected audio directory is unavailable.")
        except OSError as exc:
            raise DataStoreError("Protected audio directory is unavailable.") from exc
        path = directory / (object_id.hex + ".ttaudio")
        _check_path(path)
        return path

    def write_audio(self, object_id: UUID, data: bytes, *, expected_revision: str) -> None:
        """Publish an immutable authenticated object; never overwrite another object.

        The state and object are separate transactions. A caller must handle
        unreferenced objects and only publish a catalog after verifying them.
        """
        with _exclusive_lock(self.lock_path):
            snapshot, key, _ = self._open(self._read())
            if snapshot.revision != expected_revision:
                raise DataStoreError("Protected profile changed; reload before writing audio.")
            path = self._audio_path(object_id, create_dir=True)
            envelope = seal_profile_data(key, data, purpose="audio", object_id=object_id)
            _write_ciphertext(path, envelope, create=True)

    def _read_audio_object(self, key: bytes, object_id: UUID) -> bytes:
        path = self._audio_path(object_id, create_dir=False)
        try:
            with path.open("rb") as stream:
                envelope = stream.read(MAX_PLAINTEXT_BYTES + 65)
        except OSError as exc:
            raise DataStoreError("Protected audio could not be read.") from exc
        return open_profile_data(key, envelope, purpose="audio", object_id=object_id)

    def read_audio(self, object_id: UUID, *, expected_revision: str | None = None) -> bytes:
        """Read an authentic bounded audio object without creating one."""
        with _exclusive_lock(self.lock_path):
            snapshot, key, _ = self._open(self._read())
            if expected_revision is not None and snapshot.revision != expected_revision:
                raise DataStoreError("Protected profile changed; reload before reading audio.")
            return self._read_audio_object(key, object_id)

    def _inspect_audio_inventory(self, key: bytes) -> tuple[AudioObjectInfo, ...]:
        """Under the store lock, authenticate all canonical objects and bound the read."""
        directory = self.path.with_name(self.path.name + ".audio")
        if directory.is_symlink() or directory.is_junction():
            raise DataStoreError("Unsafe protected audio directory.")
        if not _path_present(directory):
            return ()
        if not directory.is_dir():
            raise DataStoreError("Unsafe protected audio directory.")
        observed: list[AudioObjectInfo] = []
        total = 0
        try:
            for path in directory.iterdir():
                if (
                    len(observed) >= 4000
                    or path.is_symlink() or path.is_junction() or not path.is_file()
                    or not path.name.endswith(".ttaudio")
                ):
                    raise DataStoreError("Unexpected or oversized protected audio inventory.")
                object_id = UUID(hex=path.name[:-len(".ttaudio")])
                if path.name != object_id.hex + ".ttaudio":
                    raise DataStoreError("Noncanonical protected audio object name.")
                data = self._read_audio_object(key, object_id)
                total += len(data)
                if total > MAX_PLAINTEXT_BYTES:
                    raise DataStoreError("Protected audio inventory exceeds the size limit.")
                observed.append(
                    AudioObjectInfo(object_id, len(data), hashlib.sha256(data).hexdigest())
                )
        except (OSError, ValueError) as exc:
            raise DataStoreError("Protected audio inventory could not be inspected.") from exc
        return tuple(sorted(observed, key=lambda row: row.object_id.hex))

    def inspect_audio_inventory(self, *, expected_revision: str) -> tuple[AudioObjectInfo, ...]:
        """Authenticate actual audio inventory without modifying any object or state."""
        with _exclusive_lock(self.lock_path):
            snapshot, key, _ = self._open(self._read())
            if snapshot.revision != expected_revision:
                raise DataStoreError("Protected profile changed; inspect it again.")
            return self._inspect_audio_inventory(key)

    @contextmanager
    def _locked_verified_snapshot(
        self, *, expected_revision: str, expected_inventory: tuple[AudioObjectInfo, ...]
    ) -> Iterator[ProtectedSnapshot]:
        """Hold the exact reviewed stage stable while publishing a separate selector.

        The caller must not re-enter this store or acquire locks in reverse order.
        This protects cooperating writers, not hostile same-user filesystem edits.
        """
        with _exclusive_lock(self.lock_path):
            snapshot, key, _ = self._open(self._read())
            if snapshot.revision != expected_revision:
                raise DataStoreError("Protected profile changed; inspect it again.")
            if self._inspect_audio_inventory(key) != expected_inventory:
                raise DataStoreError("Protected audio inventory changed; inspect it again.")
            yield snapshot

    def save_with_verified_audio_inventory(
        self,
        state: dict[str, Any],
        *,
        expected_revision: str,
        expected_inventory: tuple[AudioObjectInfo, ...],
    ) -> ProtectedSnapshot:
        """Commit a reviewed catalog update, without creating or removing audio files."""
        with _exclusive_lock(self.lock_path):
            snapshot, key, wrapped = self._open(self._read())
            if snapshot.revision != expected_revision:
                raise DataStoreError("Protected profile changed; inspect it again.")
            if self._inspect_audio_inventory(key) != expected_inventory:
                raise DataStoreError("Protected audio inventory changed; inspect it again.")
            updated, data = self._prepare_update(snapshot, key, wrapped, state)
            _write_ciphertext(self.path, data, create=False)
            return updated
