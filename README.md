# Cold-Case-Database

A local-first, source-cited workspace for organizing unsolved-case records, dated claims, and research leads for careful human review.

## Setup

Requires Python 3.11 or newer. The application uses only the Python standard library.

```console
python -m pip install -e .
coldcase init
```

By default, the SQLite database is stored outside this checkout at
`~/.cold-case-database/cold-case.sqlite3`. Use `--db PATH` on any command to
select another local database. Keep case data and source captures out of Git.

## CLI example

Create a case and a source. Publication, underlying event, and access dates are
separate fields; dates use `YYYY-MM-DD`.

```console
coldcase add-case --title "Unsolved case" --jurisdiction "County, State" --event-date 1998-04-12
coldcase add-source --title "Archived newspaper report" --publisher "Example News" --url https://example.org/article --publication-date 1998-04-13 --event-date 1998-04-12 --access-date 2026-11-29
coldcase add-claim --case-id CASE_ID --statement "The report describes a documented event." --claim-type reported_fact
coldcase link-source --claim-id CLAIM_ID --source-id SOURCE_ID --relation supports --passage "Relevant source passage."
coldcase review-claim --claim-id CLAIM_ID --status accepted --rationale "Checked the cited passage."
coldcase show-case --case-id CASE_ID
coldcase export-case --case-id CASE_ID --output case-dossier.json
coldcase import-case --input case-dossier.json
coldcase import-case --input case-dossier.json --apply
```

Create a consistent SQLite backup and run a read-only integrity/provenance
audit:

```console
coldcase backup --output cold-case-backup.sqlite3
coldcase backup --output cold-case-backup.sqlite3 --force
coldcase audit
```

Backups use SQLite's backup API and are verified with `integrity_check` and
`foreign_key_check` before atomically replacing or creating the destination.
An existing destination is not overwritten without `--force`, and the active
database cannot be its own backup destination. `audit` does not modify the
database; it reports SQLite integrity, foreign keys, Cold Case/schema metadata,
stored dates, and candidate-basis hash results as deterministic JSON. It exits
with a nonzero status if any check fails.

Claims start unreviewed. A review requires at least one linked source and is
saved to an append-only review history. Source links distinguish `supports`,
`contradicts`, and `contextualizes`.

Generate and review conservative candidate links between reviewed claims from
different cases:

```console
coldcase suggest-links
coldcase candidate-links --status pending
coldcase review-link --candidate-id CANDIDATE_ID --status rejected --rationale "The shared terms refer to different events."
```

Suggestions are based only on shared source citations or lexical overlap. Their
basis and algorithm version are stored for review. A candidate-link decision
does not change either claim's review status.

`export-case` writes a deterministic JSON dossier with format `cold-case-dossier`
and `format_version: 2`. It includes the case, claims and linked source
provenance, related review history, and candidate links involving those claims
with both claims' details, evidence basis, algorithm version, review status,
evidence-basis hash, and rationale. Array ordering is stable and the export
contains no generated timestamp. The command opens the database read-only and
writes the file atomically. Existing output files are preserved unless `--force`
is explicit:

```console
coldcase export-case --case-id CASE_ID --output case-dossier.json --force
```

`import-case` accepts format version 2 dossiers. It validates the complete JSON
structure and provenance before comparing anything with the local database.
Input is capped at 10 MiB. By default it is preview-only: the JSON report counts
new and identical records, skipped candidate links whose counterpart claims
are absent or differ locally, and ID conflicts. Preview does not modify the
database. Add `--apply` to import in one SQLite transaction; conflicts abort
the whole import. Existing IDs must have identical content for repeat imports
to be idempotent. Candidate counterpart claims are never created implicitly.
Applying an import preserves dossier IDs, timestamps, provenance, and included
review history.

Feed monitoring is opt-in and only checks RSS/Atom feeds explicitly configured
by the local user:

```console
coldcase add-feed --name "Public archive updates" --url https://example.org/feed.xml --keywords "case phrase" "archive term"
coldcase monitor
coldcase schedule-monitor --interval-hours 12
coldcase monitor --loop
coldcase monitor --loop --interval-hours 24
coldcase hits --status pending
coldcase review-hit --hit-id HIT_ID --status dismissed --rationale "Not relevant to this case."
```

Use `schedule-monitor` to save a local interval in the database; it accepts
values from 1 through 168 (inclusive). `monitor --loop` checks feeds
immediately, then uses that saved interval (24 hours by default). An explicit
`--interval-hours` on `monitor --loop` overrides the saved value for that run
without changing it. Keep the loop process running for scheduled checks; no
hosted scheduler or service is used.

The monitor permits only HTTPS on the standard port, rejects destinations that
resolve to non-public IP addresses, revalidates every redirect, limits response
size and redirect count, and never crawls entry links. Matching feed entries are
unverified review candidates; changed snapshots are retained separately.

## Boundaries

- This repository and CLI are for Cold Case research only; each local database
  has a Cold Case application identity.
- Shared citations and text overlap are discovery aids, not corroboration or
  findings. The software does not infer suspects, guilt, identity, motive, or
  coordination.
- There is no public UI, hosted service or scheduler, general web search,
  neural inference, law-enforcement tip/duplicate integration, or automatic
  claim creation from feed entries.
- Do not add sensitive case data, private personal information, credentials,
  or source captures to this repository. Feed content is unverified and should
  be used only where access and reuse are permitted.
- The database is local and has no authentication, encryption, or multi-user
  access controls. Do not expose it or the CLI as a network service.

## Development

Run the fixture-based test suite with:

```console
python -m unittest discover -s tests -v
```
