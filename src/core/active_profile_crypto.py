"""Cryptographic primitives for a future protected active profile.

These functions do not alter existing profiles or persist keys. The repository,
backup, audio and migration callers must be integrated and tested separately.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from utils import DataStoreError

KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16
MAX_PLAINTEXT_BYTES = 128 * 1024 * 1024
MAX_WRAPPED_KEY_BYTES = 65536
_MAGIC = b"TTPE\x01"
_PURPOSE = {"state": b"S", "audio": b"A"}
_HEADER_BYTES = len(_MAGIC) + 1 + NONCE_BYTES
_DPAPI_ENTROPY = b"TransTools active profile key v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01

Purpose = Literal["state", "audio"]


def _check_key(key: bytes) -> None:
    if len(key) != KEY_BYTES:
        raise DataStoreError("Invalid active-profile encryption key.")


def generate_profile_key() -> bytes:
    """Generate an independent AES-256 key; callers must protect it before storage."""
    return AESGCM.generate_key(bit_length=256)


def seal_profile_data(key: bytes, plaintext: bytes, *, purpose: Purpose, object_id: UUID) -> bytes:
    """Authenticate and encrypt one bounded object with a fresh random nonce.

    The caller must supply the same stable identity and purpose on opening.
    The object identity is associated data, not a secret or a stored plaintext field.
    """
    _check_key(key)
    if len(plaintext) > MAX_PLAINTEXT_BYTES:
        raise DataStoreError("Active-profile object exceeds the supported size.")
    nonce = os.urandom(NONCE_BYTES)
    header = _MAGIC + _PURPOSE[purpose] + nonce
    return header + AESGCM(key).encrypt(nonce, plaintext, header + object_id.bytes)


def open_profile_data(key: bytes, envelope: bytes, *, purpose: Purpose, object_id: UUID) -> bytes:
    """Open only a recognized, authentic envelope; never fall back to plaintext."""
    _check_key(key)
    if not _HEADER_BYTES + TAG_BYTES <= len(envelope) <= (
        _HEADER_BYTES + MAX_PLAINTEXT_BYTES + TAG_BYTES
    ):
        raise DataStoreError("Invalid or oversized protected active-profile object.")
    prefix = _MAGIC + _PURPOSE[purpose]
    if not envelope.startswith(prefix):
        raise DataStoreError("Unexpected active-profile object format or purpose.")
    header = envelope[:_HEADER_BYTES]
    nonce = header[-NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, envelope[_HEADER_BYTES:], header + object_id.bytes)
    except InvalidTag as exc:
        raise DataStoreError("Active-profile authentication failed; preserve the data.") from exc


class _DataBlob(ctypes.Structure):
    """Windows DATA_BLOB ABI."""

    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _input_blob(value: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    return _DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _dpapi_transform(value: bytes, *, protect: bool) -> bytes:
    """Call native current-user DPAPI; fail closed if unavailable or unsuccessful."""
    if os.name != "nt":
        raise DataStoreError("Windows user key protection is unavailable on this platform.")
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer = ctypes.POINTER(_DataBlob)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    if protect:
        transform = crypt.CryptProtectData
        description_type = wintypes.LPCWSTR
    else:
        transform = crypt.CryptUnprotectData
        description_type = ctypes.POINTER(wintypes.LPWSTR)
    transform.argtypes = [
        pointer, description_type, pointer, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, pointer,
    ]
    transform.restype = wintypes.BOOL
    incoming, in_buffer = _input_blob(value)
    entropy, entropy_buffer = _input_blob(_DPAPI_ENTROPY)
    outgoing = _DataBlob()
    try:
        if not transform(
            ctypes.byref(incoming), None, ctypes.byref(entropy),
            None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(outgoing),
        ):
            raise DataStoreError("Windows could not protect or unlock the active-profile key.")
        if not outgoing.pbData or not 0 < outgoing.cbData <= MAX_WRAPPED_KEY_BYTES:
            raise DataStoreError("Windows returned an invalid protected key.")
        return ctypes.string_at(outgoing.pbData, outgoing.cbData)
    finally:
        if outgoing.pbData:
            if 0 < outgoing.cbData <= MAX_WRAPPED_KEY_BYTES:
                ctypes.memset(outgoing.pbData, 0, outgoing.cbData)
            kernel.LocalFree(ctypes.cast(outgoing.pbData, ctypes.c_void_p))
        ctypes.memset(in_buffer, 0, len(value))
        ctypes.memset(entropy_buffer, 0, len(_DPAPI_ENTROPY))


class WindowsUserKeyProtector:
    """Wrap a profile key to the current Windows user, not the whole machine."""

    @staticmethod
    def wrap(key: bytes) -> bytes:
        _check_key(key)
        return _dpapi_transform(key, protect=True)

    @staticmethod
    def unwrap(wrapped: bytes) -> bytes:
        if not 0 < len(wrapped) <= MAX_WRAPPED_KEY_BYTES:
            raise DataStoreError("Invalid protected active-profile key.")
        key = _dpapi_transform(wrapped, protect=False)
        _check_key(key)
        return key
