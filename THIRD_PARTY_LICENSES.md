# Third-Party Licenses

This project is distributed under the MIT License and uses the following third-party libraries.

## Runtime dependencies

| Package | License (reported) |
| --- | --- |
| numpy | BSD-3-Clause (project metadata may omit explicit `License` field) |
| pandas | BSD-3-Clause |
| matplotlib | Matplotlib license (BSD-compatible) |
| sounddevice | MIT |
| librosa | ISC |
| soundfile | BSD-3-Clause |
| openpyxl | MIT |
| XlsxWriter | BSD-2-Clause (installed distribution metadata; protected XLSX in-memory writer) |
| python-dotenv | BSD-3-Clause |
| pillow | HPND / PIL Software License (per Pillow distribution) |
| reportlab | BSD |
| cryptography | Apache-2.0 OR BSD-3-Clause |

## Notes

- The table records the primary licenses of direct dependencies, not all bundled or transitive components. Review the exact installed distributions and their license texts before redistribution.
- The date picker and month view are implemented in-house using Python's standard-library Tkinter and calendar modules. Earlier releases used tkcalendar (GPL-3.0-or-later); the earlier MIT entry for that package was incorrect. Tkinter, Tcl and Tk retain their own upstream terms.
- TransTools stores data locally and does not require online services in v1.
- If dependencies change, this file must be updated manually.
