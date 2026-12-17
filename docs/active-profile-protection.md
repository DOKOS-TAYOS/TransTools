# Active profile protection: implementation stages

Status: proposed integration contract; the cryptographic primitives do not yet change the active profile. Do not describe the current profile as encrypted or migrate files until the storage, recovery, backup and UI gates pass.

## Current data and threat model

The current profile and history are separate JSON documents, while the voice tone key is a neighboring plaintext Fernet key. The active data folder also contains optional WAVs and legacy JSON, and may be configured to a user-selected path. AppService creates/loads the voice key and migrates legacy tone records; profile/history updates are individually atomic but not a single transaction. Current portable .ttbackup v1 encrypts those JSON files, the old tone key and audio together, then restores using local plaintext staging. Individual exports are intentionally readable and require separate disclosure/choice. Diagnostic logs can include paths/errors and must not be used for sensitive payloads.

Protect confidentiality and integrity against reading/copying managed profile files without access to the authorized key. This does not isolate a malicious process in the same logged-in Windows account, defeat a compromised OS or eliminate file-system remnants, paging, external copies or logs. There is no secure-erasure guarantee.

## Windows design

- A random AES-256 data key per profile, independently wrapped using native current-user Windows DPAPI (no machine-wide flag, no interactive prompt). [CryptProtectData](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) and [CryptUnprotectData](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptunprotectdata) document its scope and limits. Failure must not create a replacement key or fall back to plaintext.
- A versioned authenticated AES-GCM envelope with fresh random 96-bit nonce and purpose plus stable UUID in associated data. The primitive uses a bounded 128 MiB object; review limits and large-profile/audio handling before adoption. Use a single atomic state envelope including profile/history and the original voice key (or migrate verified decrypted pitch data), plus separately protected audio objects with stable identities. Keep plaintext only in memory during normal managed storage writes. No hidden plaintext WAV unless the user explicitly exports a readable copy.
- A future durable storage layer should commit a complete encrypted state atomically using a same-directory temporary ciphertext file and flush/fsync; audio objects need an explicit transaction/orphan policy. No old profile deletion before verified successful migration. Mark protected format explicitly, reject corrupt/missing state/key and do not silently bootstrap legacy data beside a protected profile. Test interrupted writes, stale transactions, concurrent instances and recovery.
- Validate a migration of the old profile, history, raw key, legacy records and any audio before touching original files. Authenticate existing tone tokens with the actual key, detect missing/mismatched parts, and prove roundtrip equivalence. Stage encrypted files only, preserve old data on failure. A verified protected portable backup is essential before removing originals; explain ordinary deletion cannot guarantee secure erase.
- Non-Windows: preserve current supported behavior until a separately reviewed passphrase/keychain flow is implemented, never label it protected merely because a file has POSIX permissions. The Windows protector rejects other platforms. A portable passphrase-derived key or OS keychain should be independently designed, not an automatic plaintext fallback.

## Portable backup and lifecycle

A per-user DPAPI key is not a portable backup. Define a new authenticated portable format containing logical state and audio (or a separately password-wrapped data key) with a memory-hard KDF, explicit compatibility for v1 and legacy imports. On restore validate in memory, encrypt directly for the destination profile/account, avoid plaintext transaction staging, preserve the current profile on authentication/migration failure. Test cross-account, new machine recovery, lost keys, invalid paths, interrupted operations, reset/uninstall and external destination behavior. Update the UI to distinguish active protection, protected backups, explicit readable exports and user-controlled deletion. Maintain accessible recovery from startup failure.

## Delivery order

1. Land isolated AES-GCM and DPAPI primitives with synthetic CI; do not activate them in the current repository.
2. Develop and test the versioned storage layer and explicit migration/rollback with synthetic fixtures, including failure injection and two-instance behavior.
3. Integrate portable backup/import and audio handling, legacy compatibility, user-visible recovery, deletion and no implicit plaintext fallback.
4. Only then enable protection for the Windows Store edition; verify actual installed same-user restart, other-user rejection, failed migration recovery, permission denial, missing keys, upgrades, uninstallation and exports. Review actual privacy/store requirements separately.

No implementation stage by itself establishes legal compliance.
