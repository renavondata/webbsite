#!/usr/bin/env bash
# backup-producer.sh -- write the one thing on this box that is not derivable
# from git to stdout, for a backup job to encrypt and ship.
#
# That thing is the enigma database (schemas enigma + ccass, ~72 GB): the May
# 2026 base dump in R2 plus every daily refresh since. The refresh feed is
# overwritten upstream each day, so post-freeze rows exist only here and in
# renavon's warehouse. pg_dump -Fc streams (no local temp file; the box has
# less free disk than the database), --no-owner/--no-acl so a restore into a
# fresh cluster does not need the original roles to exist first.
#
# Run it as the postgres OS user: the dump then uses peer auth, with no password.
# It must stay self-contained, and its stderr may land in an alert, so it must never
# print a secret. Restore: pg_restore -j4 -d enigma <file>, then scripts/db_build.sh
# builds the indexes and derived tables. deploy/README.md "Rebuild the data".
set -euo pipefail
# Derived tables (database/derived/*.sql, `backup: exclude-data`) are a function
# of git and the other tables: their definitions are dumped, their rows are not
# (people_search alone is ~6 GB), and webbsite-db-build rebuilds them after a
# restore. tests/test_assert_box.py keeps this list equal to those headers.
exec pg_dump -Fc --no-owner --no-acl --dbname=enigma \
    --exclude-table-data=enigma.people_search \
    --exclude-table-data=enigma.people_tokfreq
