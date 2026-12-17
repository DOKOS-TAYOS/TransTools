"""Security and compatibility tests for portable profile backups."""

from __future__ import annotations

import io
import os
import zipfile
from datetime import datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core import protected_backup
from core.privacy import VoicePrivacyService
from core.profile_transfer import export_protected_profile, import_protected_profile
from utils import DataStoreError

_PASSWORD = "synthetic-only-passphrase"
_TIMESTAMP = datetime(2026, 12, 17, 12, 0, 0)


def _profile(root: Path, label: str) -> None:
    root.mkdir()
    (root / "patient_profile.json").write_text(
        '{"name":"' + label + '"}', encoding="utf-8"
    )
    privacy = VoicePrivacyService(root / ".voice_metrics.key")
    token = privacy.encrypt_metrics({"pitch": 123})
    (root / "patient_history.json").write_text(
        '{"records":{"voice":[{"tone_encrypted":"' + token + '"}]}}',
        encoding="utf-8",
    )
    (root / "audio").mkdir()
    (root / "audio" / "sample.wav").write_bytes(label.encode())


def test_protected_roundtrip_and_no_plaintext(tmp_path: Path) -> None:
    source, target, exports = tmp_path / "source", tmp_path / "target", tmp_path / "exports"
    _profile(source, "synthetic-confidential-source")
    _profile(target, "old-profile")
    (target / "unrelated.txt").write_text("keep", encoding="utf-8")
    backup = export_protected_profile(exports, _PASSWORD, source, _TIMESTAMP)
    assert backup.suffix == ".ttbackup"
    assert list(exports.iterdir()) == [backup]
    encrypted = backup.read_bytes()
    assert b"synthetic-confidential-source" not in encrypted
    assert b"patient_profile.json" not in encrypted
    assert (source / ".voice_metrics.key").read_bytes().strip() not in encrypted
    import_protected_profile(backup, _PASSWORD, target)
    for name in ("patient_profile.json", "patient_history.json", ".voice_metrics.key",
                 "audio/sample.wav"):
        assert (target / name).read_bytes() == (source / name).read_bytes()
    assert (target / "unrelated.txt").read_text(encoding="utf-8") == "keep"
    assert not list(tmp_path.glob(".transtools_import_*"))


def test_wrong_password_tampering_and_collision_preserve_data(tmp_path: Path) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    _profile(source, "new")
    _profile(target, "old")
    backup = export_protected_profile(tmp_path, _PASSWORD, source, _TIMESTAMP)
    original_backup = backup.read_bytes()
    original_profile = (target / "patient_profile.json").read_bytes()
    with pytest.raises(DataStoreError):
        export_protected_profile(tmp_path, _PASSWORD, source, _TIMESTAMP)
    assert backup.read_bytes() == original_backup
    with pytest.raises(DataStoreError):
        import_protected_profile(backup, "incorrect-password", target)
    backup.write_bytes(original_backup[:-1] + bytes([original_backup[-1] ^ 1]))
    with pytest.raises(DataStoreError):
        import_protected_profile(backup, _PASSWORD, target)
    backup.write_bytes(original_backup[:30])
    with pytest.raises(DataStoreError):
        import_protected_profile(backup, _PASSWORD, target)
    assert (target / "patient_profile.json").read_bytes() == original_profile
    assert not list(tmp_path.glob(".transtools_import_*"))


def test_authenticated_archive_with_unsafe_path_is_rejected(tmp_path: Path) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../outside.txt", "synthetic")
    salt = os.urandom(protected_backup._SALT_SIZE)
    nonce = os.urandom(protected_backup._NONCE_SIZE)
    header = protected_backup._MAGIC + salt + nonce
    backup = tmp_path / "malicious.ttbackup"
    backup.write_bytes(
        header + AESGCM(protected_backup._key(_PASSWORD, salt)).encrypt(
            nonce, buffer.getvalue(), header
        )
    )
    with pytest.raises(DataStoreError):
        import_protected_profile(backup, _PASSWORD, tmp_path / "target")
    assert not (tmp_path / "outside.txt").exists()
    assert not (tmp_path / "target").exists()


def test_size_limit_and_short_password_do_not_create_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    _profile(source, "synthetic")
    exports = tmp_path / "exports"
    with pytest.raises(DataStoreError):
        export_protected_profile(exports, "short", source)
    monkeypatch.setattr(protected_backup, "_MAX_BYTES", 1)
    with pytest.raises(DataStoreError):
        export_protected_profile(exports, _PASSWORD, source)
    assert not exports.exists()
