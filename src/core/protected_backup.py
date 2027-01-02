"""Password-protected portable profile archives (versions 1 and 2).

The complete ZIP payload, including filenames and the old voice key, is
authenticated and encrypted. Fixed KDF parameters prevent untrusted archives
from selecting resource costs. This format is independent of future OS-bound
local storage. No plaintext archive is written during export.
"""

from __future__ import annotations

import io
import os
import re
import stat
import zipfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from core.legacy_profile_migration import valid_managed_name, validate_legacy_snapshot
from core.protected_state_store import _path_present
from utils import DataStoreError

_MAGIC = b"TRANSTOOLS-BACKUP\x01"
_MAGIC_V2 = b"TRANSTOOLS-BACKUP\x02"
_SALT_SIZE = 16
_NONCE_SIZE = 12
_HEADER_SIZE = len(_MAGIC) + _SALT_SIZE + _NONCE_SIZE
_TAG_SIZE = 16
_MAX_BYTES = 128 * 1024 * 1024
_MAX_ARCHIVE_BYTES = _MAX_BYTES + 2 * 1024 * 1024
_MAX_FILES = 4000
_REQUIRED = frozenset({"patient_profile.json", "patient_history.json", ".voice_metrics.key"})
_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
)
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,120}\Z")


def _key(password: str, salt: bytes) -> bytes:
    """Derive a key with the fixed v1/v2 scrypt parameters."""
    if not password or len(password) > 1024:
        raise DataStoreError("La contraseña está vacía o es demasiado larga.")
    return Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password.encode("utf-8"))


def _safe_name(name: str) -> bool:
    if name in _REQUIRED:
        return True
    parts = name.split("/")
    return (
        len(parts) == 2
        and parts[0] == "audio"
        and bool(_SAFE_SEGMENT.fullmatch(parts[1]))
        and parts[1] not in {".", ".."}
        and not parts[1].endswith(".")
        and parts[1].split(".")[0].upper() not in _RESERVED
    )


def _read_bounded(path: Path, limit: int) -> bytes:
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise DataStoreError("La copia contiene un archivo no regular o enlace simbólico.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise DataStoreError("La copia protegida supera el límite de tamaño (128 MiB).")
    return data


def make_archive(source: Path, password: str) -> bytes:
    """Snapshot managed files and encrypt the archive entirely in memory."""
    if len(password) < 12:
        raise DataStoreError("Usa una contraseña de al menos 12 caracteres.")
    paths = [(name, source / name) for name in sorted(_REQUIRED)]
    audio = source / "audio"
    if _path_present(audio):
        if audio.is_symlink() or audio.is_junction() or not audio.is_dir():
            raise DataStoreError("La carpeta de audio no es válida.")
        paths.extend((f"audio/{path.name}", path) for path in sorted(audio.iterdir()))
    if len(paths) > _MAX_FILES:
        raise DataStoreError("La copia contiene demasiados archivos.")

    buffer = io.BytesIO()
    remaining = _MAX_BYTES
    seen: set[str] = set()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, path in paths:
            if not _safe_name(name) or name.casefold() in seen:
                raise DataStoreError("La copia contiene un nombre de archivo no compatible.")
            seen.add(name.casefold())
            data = _read_bounded(path, remaining)
            remaining -= len(data)
            archive.writestr(name, data)
    return _encrypt_payload(buffer.getvalue(), password, _MAGIC)


def make_portable_archive(contents: dict[str, bytes], password: str) -> bytes:
    """Encode a validated completed-stage logical snapshot as version 2."""
    if len(password) < 12:
        raise DataStoreError("Usa una contraseña de al menos 12 caracteres.")
    validate_legacy_snapshot(contents)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, value in sorted(contents.items()):
            archive.writestr(name, value)
    return _encrypt_payload(buffer.getvalue(), password, _MAGIC_V2)


def _encrypt_payload(payload: bytes, password: str, magic: bytes) -> bytes:
    if len(payload) > _MAX_ARCHIVE_BYTES:
        raise DataStoreError("La copia protegida supera el límite de tamaño.")
    salt = os.urandom(_SALT_SIZE)
    nonce = os.urandom(_NONCE_SIZE)
    header = magic + salt + nonce
    return header + AESGCM(_key(password, salt)).encrypt(nonce, payload, header)


def read_archive(path: Path, password: str) -> dict[str, bytes]:
    """Authenticate and validate the entire archive before any local restore."""
    return _decode_archive(
        _read_bounded(path, _MAX_ARCHIVE_BYTES + _HEADER_SIZE + _TAG_SIZE),
        password, allow_v2=False,
    )


def read_portable_archive(path: Path, password: str) -> dict[str, bytes]:
    """Authenticate either version for direct protected staging, never legacy restore."""
    return decode_portable_archive(read_portable_envelope(path), password)


def read_portable_envelope(path: Path) -> bytes:
    """Read bounded ciphertext for exact review; bytes are not yet authenticated."""
    return _read_bounded(path, _MAX_ARCHIVE_BYTES + _HEADER_SIZE + _TAG_SIZE)


def decode_portable_archive(data: bytes, password: str) -> dict[str, bytes]:
    """Authenticate a bounded in-memory version 1 or 2 archive."""
    return _decode_archive(data, password, allow_v2=True)


def _decode_archive(data: bytes, password: str, *, allow_v2: bool) -> dict[str, bytes]:
    v2 = data.startswith(_MAGIC_V2) and allow_v2
    if (
        not _HEADER_SIZE + _TAG_SIZE <= len(data) <=
            _MAX_ARCHIVE_BYTES + _HEADER_SIZE + _TAG_SIZE
        or not (data.startswith(_MAGIC) or v2)
    ):
        raise DataStoreError("Formato de copia protegida desconocido o incompleto.")
    safe_name = valid_managed_name if v2 else _safe_name
    header = data[:_HEADER_SIZE]
    salt = header[len(_MAGIC):len(_MAGIC) + _SALT_SIZE]
    nonce = header[-_NONCE_SIZE:]
    try:
        payload = AESGCM(_key(password, salt)).decrypt(nonce, data[_HEADER_SIZE:], header)
    except InvalidTag as exc:
        raise DataStoreError("Contraseña incorrecta o copia protegida dañada.") from exc

    result: dict[str, bytes] = {}
    seen: set[str] = set()
    remaining = _MAX_BYTES
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = archive.infolist()
            if len(entries) > _MAX_FILES:
                raise DataStoreError("La copia contiene demasiados archivos.")
            for entry in entries:
                name = entry.filename
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (
                    not safe_name(name)
                    or entry.orig_filename != name
                    or name.casefold() in seen
                    or entry.is_dir()
                    or mode not in {0, stat.S_IFREG}
                    or entry.compress_type != zipfile.ZIP_STORED
                    or entry.file_size > remaining
                ):
                    raise DataStoreError("La copia contiene un archivo no permitido.")
                seen.add(name.casefold())
                with archive.open(entry) as stream:
                    content = stream.read(remaining + 1)
                if len(content) != entry.file_size or len(content) > remaining:
                    raise DataStoreError("Tamaño de archivo no válido.")
                remaining -= len(content)
                result[name] = content
    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
        raise DataStoreError("La copia protegida contiene datos no válidos.") from exc
    if not _REQUIRED.issubset(result):
        raise DataStoreError("Faltan archivos necesarios del perfil.")
    if v2:
        validate_legacy_snapshot(result)
    return result


def stage_archive(contents: dict[str, bytes], destination: Path) -> None:
    """Write validated plaintext only in the local restore transaction directory."""
    destination.mkdir(parents=True, mode=0o700, exist_ok=False)
    for name, data in contents.items():
        if not _safe_name(name):
            raise DataStoreError("La copia contiene un archivo no permitido.")
        path = destination / name
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
