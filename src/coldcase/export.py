"""Read-only, deterministic case-dossier exports."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path


DOSSIER_FORMAT = "cold-case-dossier"
DOSSIER_FORMAT_VERSION = 1


def _claim_details(db: sqlite3.Connection, claim_id: str) -> dict:
    row = db.execute(
        """SELECT c.id AS claim_id,c.case_id,k.title AS case_title,
                  c.statement,c.claim_type,c.status,c.created_at
           FROM claims c JOIN cases k ON k.id=c.case_id
           WHERE c.id=?""",
        (claim_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"candidate link references missing claim {claim_id}")
    claim = dict(row)
    claim["sources"] = [
        dict(source) for source in db.execute(
            """SELECT s.id AS source_id,s.title,s.publisher,s.url,s.publication_date,
                      s.event_date,s.access_date,s.archive_url,s.sha256,s.notes,
                      cs.relation,cs.passage
               FROM claim_sources cs JOIN sources s ON s.id=cs.source_id
               WHERE cs.claim_id=?
               ORDER BY s.id,cs.relation""",
            (claim_id,),
        )
    ]
    return claim


def read_case_dossier(database_path: str | Path, case_id: str) -> dict:
    """Read one case and all related provenance without initializing or writing."""
    path = Path(database_path).resolve()
    try:
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as error:
        raise ValueError(f"could not open Cold Case database: {error}") from error
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        metadata = db.execute(
            "SELECT value FROM app_metadata WHERE key='application_id'"
        ).fetchone()
        if metadata is None or metadata["value"] != "cold-case":
            raise ValueError("database is not a Cold Case database")

        case_row = db.execute(
            "SELECT * FROM cases WHERE id=?", (case_id,)
        ).fetchone()
        if case_row is None:
            raise ValueError(f"case_id does not exist in this database: {case_id}")
        case = dict(case_row)

        claims = []
        for row in db.execute(
            "SELECT id FROM claims WHERE case_id=? ORDER BY id", (case_id,)
        ):
            claims.append(_claim_details(db, row["id"]))
        claim_ids = [claim["claim_id"] for claim in claims]

        candidates = []
        candidate_ids = []
        if claim_ids:
            marks = ",".join("?" for _ in claim_ids)
            rows = db.execute(
                f"""SELECT * FROM candidate_links
                    WHERE claim_a_id IN ({marks}) OR claim_b_id IN ({marks})
                    ORDER BY id""",
                (*claim_ids, *claim_ids),
            )
            for row in rows:
                candidate = dict(row)
                candidate_ids.append(candidate["id"])
                candidate["evidence_basis"] = json.loads(
                    candidate.pop("basis_json")
                )
                candidate.pop("basis_sha256")
                candidate["claim_a"] = _claim_details(db, candidate["claim_a_id"])
                candidate["claim_b"] = _claim_details(db, candidate["claim_b_id"])
                candidates.append(candidate)

        relevant_objects = [
            ("case", case_id),
            *(("claim", claim_id) for claim_id in claim_ids),
            *(
                ("source", source["source_id"])
                for claim in claims
                for source in claim["sources"]
            ),
            *(("candidate_link", candidate_id) for candidate_id in candidate_ids),
        ]
        event_clauses = " OR ".join(
            "(object_type=? AND object_id=?)" for _ in relevant_objects
        )
        review_history = []
        if relevant_objects:
            event_params = tuple(
                value for object_pair in relevant_objects for value in object_pair
            )
            review_history = [
                dict(event) for event in db.execute(
                    f"""SELECT object_type,object_id,action,rationale,actor,created_at
                        FROM review_events WHERE {event_clauses}
                        ORDER BY created_at,id""",
                    event_params,
                )
            ]

        return {
            "format": DOSSIER_FORMAT,
            "format_version": DOSSIER_FORMAT_VERSION,
            "case": case,
            "claims": claims,
            "candidate_links": candidates,
            "review_history": review_history,
        }
    except sqlite3.Error as error:
        raise ValueError(f"could not read Cold Case database: {error}") from error
    finally:
        db.close()


def write_dossier(
    output_path: str | Path, dossier: dict, force: bool = False
) -> None:
    """Write JSON atomically, refusing existing paths unless force is explicit."""
    output = Path(output_path)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(dossier, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())

        if force:
            os.replace(temporary_path, output)
            temporary_path = None
        else:
            try:
                os.link(temporary_path, output)
            except FileExistsError as error:
                raise FileExistsError(
                    f"output already exists: {output}; pass --force to replace it"
                ) from error
            os.unlink(temporary_path)
            temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
