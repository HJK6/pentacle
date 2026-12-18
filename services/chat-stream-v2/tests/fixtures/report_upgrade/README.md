# A11 upgrade fixture

The synthetic WebSocket daemon ran the services from Git commit
`075cb27fc00c2cb029d7d13d83a22168898b540e`. The harness and the requests
come from `test_a11_legacy_upgrade` at `714fe56e62391d4bbfa0b1c9a164b93514b59a35`
through its first client shutdown, with `REPORT_BASE_SERVICES` pointing to
the extracted base services.

The fixture publisher sent two version 1 reports, two phone comments on
`plan`, and two report cards. One card is open and the other is set to Later.
`comments.json` holds the base reply's comments array. Each SQL file is the
corresponding closed database exported with Python SQLite `iterdump()`.
No session database or credentials are included. A11 substitutes only the
producer generation in the notification dump to bind both cards to the
fresh synthetic session. It checks the old comment schema before startup
and the migrated schema and unchanged comments after startup.
