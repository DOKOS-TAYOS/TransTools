"""Synthetic active-profile cryptography tests; no user data or disk mutation."""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from core.active_profile_crypto import (
    KEY_BYTES,
    WindowsUserKeyProtector,
    generate_profile_key,
    open_profile_data,
    seal_profile_data,
)
from utils import DataStoreError


def test_authenticated_object_roundtrip_and_randomization() -> None:
    key = generate_profile_key()
    identity = uuid4()
    plaintext = b"synthetic sensitive test record"
    a = seal_profile_data(key, plaintext, purpose="state", object_id=identity)
    b = seal_profile_data(key, plaintext, purpose="state", object_id=identity)
    assert len(key) == KEY_BYTES
    assert a != b
    assert plaintext not in a
    assert open_profile_data(key, a, purpose="state", object_id=identity) == plaintext
    assert open_profile_data(key, b, purpose="state", object_id=identity) == plaintext


def test_reject_modified_wrong_key_wrong_identity_and_wrong_purpose() -> None:
    key = generate_profile_key()
    object_id = uuid4()
    encrypted = seal_profile_data(key, b"synthetic state", purpose="state", object_id=object_id)
    with pytest.raises(DataStoreError):
        open_profile_data(
            generate_profile_key(), encrypted, purpose="state", object_id=object_id
        )
    with pytest.raises(DataStoreError):
        open_profile_data(key, encrypted, purpose="state", object_id=uuid4())
    with pytest.raises(DataStoreError):
        open_profile_data(key, encrypted, purpose="audio", object_id=object_id)
    for index in (0, 4, 6, len(encrypted) - 1):
        altered = bytearray(encrypted)
        altered[index] ^= 1
        with pytest.raises(DataStoreError):
            open_profile_data(key, bytes(altered), purpose="state", object_id=object_id)
    with pytest.raises(DataStoreError):
        open_profile_data(key, encrypted[:-1], purpose="state", object_id=object_id)
    with pytest.raises(DataStoreError):
        open_profile_data(key, b'{"plaintext":true}', purpose="state", object_id=object_id)


def test_audio_envelope_empty_and_invalid_key() -> None:
    key = generate_profile_key()
    object_id = uuid4()
    encrypted = seal_profile_data(key, b"", purpose="audio", object_id=object_id)
    assert open_profile_data(key, encrypted, purpose="audio", object_id=object_id) == b""
    with pytest.raises(DataStoreError):
        seal_profile_data(b"short", b"sample", purpose="audio", object_id=object_id)


@pytest.mark.skipif(os.name != "nt", reason="Requires native Windows DPAPI")
def test_windows_user_key_protection() -> None:
    key = generate_profile_key()
    wrapped = WindowsUserKeyProtector.wrap(key)
    assert key not in wrapped
    assert WindowsUserKeyProtector.unwrap(wrapped) == key
    with pytest.raises(DataStoreError):
        WindowsUserKeyProtector.unwrap(b"not-a-dpapi-blob")
    with pytest.raises(DataStoreError):
        WindowsUserKeyProtector.unwrap(wrapped[:-1])


@pytest.mark.skipif(os.name == "nt", reason="Check unsupported platforms fail closed")
def test_non_windows_does_not_fall_back_to_plaintext() -> None:
    with pytest.raises(DataStoreError):
        WindowsUserKeyProtector.wrap(generate_profile_key())
    with pytest.raises(DataStoreError):
        WindowsUserKeyProtector.unwrap(b"not-a-dpapi-blob")
