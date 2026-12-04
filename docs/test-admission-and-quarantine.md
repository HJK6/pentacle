# Test admission and quarantine

The blocking selectors use the candidate's `scripts/quarantine-v2.json` as the
single effective list. Each row has an exact `id`, `owner`, `reason`, and ISO
expiry date; an expired row fails the gate. Adding a row takes effect in that
change, and removing it immediately restores blocking. Each blocking case lost
by quarantine or deletion also needs a `Coverage-Drop: <exact ID>` commit
trailer. Python IDs include the suite prefix (`daemon::`, `cli::`, or `shared::`).
The retained v1 file at `scripts/quarantine.json` serves the installed legacy
reader until its next release. New proposals update only the v2 file.
The active list is for Python cases. Quarantined cases run as advisory and cannot
change the blocking verdict. JavaScript cases use native skips in source; a skip
of a formerly blocking case also requires a coverage-loss trailer.
Nested names use a compact JSON array of ordered name components.
