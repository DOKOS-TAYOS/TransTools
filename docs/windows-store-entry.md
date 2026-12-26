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
- The actual Store entry asks for express permission to handle local personal
  records, including sensitive health and voice information, before inspecting
  or creating the protected layout or constructing its key protector. This
  bilingual, default-No prompt covers the current process only; no permission
  record is persisted or transmitted. No (including closing the prompt)
  exits without opening profiles. Yes allows the existing administration
  and selected-profile flows; it does not require entering new personal
  data, and administration can be used solely to review or delete existing
  profiles. Existing separate setup, selection, restore/import, deletion,
  microphone/retention and readable-report confirmations remain in place.
  This is a source-level consent control, not a legal or installed-test
  conclusion; the injected `launch_store` diagnostic API is unchanged.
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

## Closed-session administration (candidate integration)

The actual Windows entry now presents a separate startup/administration window
before constructing the AppService. A fresh installation first asks permission
to prepare only the empty layout. The user can create a blank slot, restore an
encrypted backup directly, or explicitly copy a closed legacy profile.
No dummy selected profile is required for restoration. Other instances and
legacy writers must be closed. The selected slot and choices display only
opaque identifiers, not personal profile details.

- A separate explicit Open action reviews the selected stage and captures the
  exact authenticated selector revision. The startup window is destroyed and
  its preference scope exits before the application session begins. A changed
  selector is rejected before the activity lease, not silently switched.
- Create a blank inactive profile, review and explicitly select, switch or
  recover a supported missing/recognized structurally damaged selector,
  create a new password-protected backup, restore to a new inactive slot,
  import legacy data with original files untouched, review/match only
  verified legacy audio references, and explicitly delete a ready selected
  or inactive slot. Existing backend review/confirmation/lease APIs remain
  authoritative. Recovery of unknown formats, lost keys, unready selected
  slots and ambiguous partial deletion remains blocked.
- Initial/retired portable restore and migration use exact source fingerprints,
  a reviewed registry context and absent opaque target. Recheck before taking
  the activity lease, inside the lease and after staging, verify the completed
  encrypted snapshot; preserve uncertain stage and original source. Initial
  activity file creation is not authorization to select or to start over.
  Legacy migration rejects invalid WAVs; unresolved references require a
  separate verified mapping action and prevent selection until resolved.
  No historical absolute path is followed by the mapping operation.
- Restore/import/blank staging never selects automatically. Delete confirms
  the specific slot, distinguishes selected-last deletion, retains retirement
  evidence and does not claim secure physical erasure. No requirement to
  purchase or create a backup before deletion.
- The admin UI is synchronous with masked password entry and a second backup
  password entry. No raw exceptions are displayed; failed actions leave the
  UI and process stopped rather than automatically retry uncertain operations.
  If closing the admin/session is uncertain, no new Tk modal is opened. The
  settings dialog directs users to close/reopen for these operations.
- The minimal injected source-entry path is retained for existing synthetic
  callers; actual Windows main always supplies the administration window.

The previous "remaining release blockers" paragraph above is historical for
the first launcher-only revision. These controls are integrated at source
candidate level. Full Windows CI, actual frozen Windows GUI/accessibility
and package acceptance (including large archive responsiveness, path
virtualization, DPAPI, microphones, update/uninstall and servicing) are still
required. Unsupported or uncertain data states require separate review;
the UI never guesses, force-deletes, or reinitializes them. No production
package, signature, installation, real data or Store submission here.

A separate orphan-audio action reviews valid authenticated unreferenced
recordings in an explicitly chosen slot, including a selected slot blocked by
an orphan. The confirmed operation adopts only verified audio-only objects
under the registry lease, without modifying original history or inventing
record timestamps/metrics. Missing or corrupt catalogued audio, unsafe paths,
invalid WAVs and unsupported selector states remain blocked.
