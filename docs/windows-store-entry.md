# Explicit Windows Store candidate source entry

The existing legacy launcher and console command remain unchanged. The future
Windows Store executable must use `src/store_main.py`, not `src/main.py`.
This is a candidate source entry, not a package, certification or release.

- Windows-only, with an absolute, existing and non-reparse `LOCALAPPDATA`;
  the dedicated root is `TransToolsStore`, separate from legacy and install
  paths. A complete existing layout has `registry/profiles` and
  `preferences`. Contacts are a bundled read-only resource at
  `data/contacts.json` relative to the entry module. Package virtualization,
  actual path properties and bundled resource layout still need Windows
  package acceptance.
- Declining new setup creates nothing. After explicit creation, the staged
  profile requires separate selection confirmation. Cancelling leaves the
  stage intact. With no authenticated selection and ambiguous history,
  the only permitted entry review is a single explicit complete slot
  satisfying the initial-selection API. The user sees the opaque slot ID
  and a warning that former selection is unknown; no new stage or implicit
  recovery is attempted. Other blocked states remain blocked.
- Authenticated sessions are reopened under the registry activity lease and
  use Windows user DPAPI, explicit contacts, a protected repository and a
  protected preference snapshot. The normal menu and onboarding are reused,
  but Settings edits only the separate allowlisted preferences, effective
  after normal close/reopen. No legacy singleton, configuration initialization,
  automatic restart or fallback is used by this entry.
- Protected-specific Spanish and English notices distinguish local encryption,
  unlocked-session access and unencrypted readable reports. Audio retention
  remains subject to the existing recording consent flow.
- A failure before session entry produces a bounded error; uncertain session
  cleanup returns a failure exit status without pumping another Tk modal
  dialog. No raw exception is displayed. An incomplete layout is preserved
  without repair. The runtime boundary is not a native diagnostic sandbox.

## Remaining release blockers

The next source integration must expose closed-session administration:
portable backup, reviewed restore, explicit selection/recovery, migration,
and confirmed deletion/retirement. The current entry blocks rather than
automatically repairing those states. Multiple existing candidates require
administration. No automatic migration or fallback is supported.

The package recipe must target the protected entry, bundle all runtime resources,
and validate the executable and MSIX on Windows with synthetic profiles,
including actual first-run path behavior, DPAPI, recording shutdown, reports,
normal reopen, uninstall/servicing, and Store identity/acceptance. The
product's licensing and publication decisions remain separate.
