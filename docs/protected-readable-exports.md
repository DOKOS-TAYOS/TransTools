# Reviewed readable reports in a protected session

A portable encrypted .ttbackup and a readable report are different operations.
CSV, XLSX, PDF and PNG are intentionally **not encrypted**. Anyone who can
access the output can read or copy it; the application does not control sharing,
synchronization, external permissions, later deletion, or other copies. The
existing legacy launcher is not changed by this gate.

## Scope and confirmation

The protected data-view export action uses the existing format/date controls
and an explicit save-file choice, then calls `review_readable_export`. The
review requires an authenticated selected session holding its registry activity
lease inside the protected runtime preferences/diagnostics scope. Isolated
stages, legacy services and expired sessions cannot use this operation.
The immutable review binds the repository instance and its exact authenticated
revision, entire canonical registry, format, inclusive dates, canonical external
filename and physical identities of its existing ancestor directories. It does
not build report frames, retain plaintext records or write a file. Its repr omits
the path, registry, revision and repository. No stage lock is held across manual
consent (the already active application continues to own the activity lease).

Only an absolute, absent, matching-extension filename outside the entire
registry is accepted. No implicit directories, relative or parent-traversal
paths, links/junctions/reparse ancestors, existing target, replacement,
alternate filename, or automatic fallback. The destination itself must be
chosen by the user; other user-controlled directories, including synchronized
or network locations, are not asserted private. The EN/ES confirmation dialog
shows the exact format, report contents, date range and canonical destination,
warns that the result will be readable by others, and defaults to No. Every
file requires a separate affirmative decision; cancellation builds no frames
and writes nothing. Direct legacy exporter calls refuse the protected runtime
scope instead of bypassing this entry.

## Encoding and publication

`export_readable(service,plan,confirmed=True)` repeats the review and requires
the same active repository and exact revision. It derives the report frames
and PDF name from one authenticated loaded state, with the established
inclusive range and weekly voice aggregation rules. CSV contains daily
summaries/counts (not daily pitch). XLSX contains the existing report sheets,
including weekly summaries, notes, medication, visits and companion datasets.
PDF retains the existing compact report and name, escaping user text in the
title; PNG contains the weekly pitch graph. Raw WAV, voice key or complete
protected profile archives are not report output. These are sensitive reports,
not anonymized datasets.

All four encoders render to memory before opening the final target. The legacy
openpyxl writer can put worksheet XML in temporary files even if its output
is a BytesIO; the protected XLSX route uses XlsxWriter with explicit
`in_memory=True`, no automatic formula, URL or numeric-string conversion and
no fallback. The new direct runtime dependency is recorded in requirements,
project metadata and the primary-license table (BSD-2-Clause reported by the
locally inspected distribution); the final exact distributions and notices
must be reviewed before Store redistribution. PNG and PDF chart rendering use
a standalone non-GUI Agg canvas; PDF and its embedded chart use streams.
The public legacy exporters retain their ordinary output mechanisms outside
the protected scope. This is a bounded output-size check, not a memory-use
guarantee; the renderer operates in memory on the selected report.

After rendering, repeat the complete review, including the unchanged
authenticated revision and destination/ancestor identities. Publish only to
the explicit final path with exclusive creation, flush and readback
verification, checking physical identity and bytes. Never overwrite an
existing file or transparently retry a failed operation. If publication fails
or is uncertain, the final path may contain a partial readable report; preserve
it for user inspection rather than automatically deleting or retrying it.
Failures are bounded and the protected UI does not stringify errors or log
private content/paths. Cancellation and failed rendering create no output.

The contract coordinates cooperating application code and the selected
registry. It is not a filesystem sandbox or hostile same-account security
boundary, not a guarantee of persistence through power loss, memory/swap
erasure, native/direct diagnostic suppression, or control over OS file chooser
history or third-party/private caches. Exact Windows GUI, native outputs and
installed acceptance remain unfinished. No real data, actual Store build,
default activation, profile deletion or signing/publication is performed.
