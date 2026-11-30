"""SQLite backup and read-only database auditing."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import date
from pathlib import Path

from coldcase.store import DATE_PATTERN

AUDIT_FORMAT = "cold-case-audit"
AUDIT_FORMAT_VERSION = 1
APPLICATION_ID = "cold-case"
SCHEMA_VERSION = "1"


def _readonly_connection(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _verify_snapshot(path: Path) -> tuple[list[str], list[tuple]]:
    db = _readonly_connection(path)
    try:
        integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
        foreign_keys = [tuple(row) for row in db.execute("PRAGMA foreign_key_check")]
    finally:
        db.close()
    if integrity != ["ok"]:
        raise ValueError(f"backup integrity check failed: {integrity}")
    if foreign_keys:
        raise ValueError(f"backup foreign-key check failed: {foreign_keys}")
    return integrity, foreign_keys


def backup_database(
    source_path: str | Path, output_path: str | Path, force: bool = False
) -> dict:
    """Create, verify, then atomically publish a consistent SQLite snapshot."""
    source = Path(source_path).resolve()
    output = Path(output_path).resolve()
    if source == output or (
        source.exists() and output.exists() and os.path.samefile(source, output)
    ):
        raise ValueError("backup destination must differ from the source database")

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=output.parent,
            prefix=f".{output.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)

        source_db = _readonly_connection(source)
        try:
            destination_db = sqlite3.connect(temporary_path)
            try:
                source_db.backup(destination_db)
            finally:
                destination_db.close()
        finally:
            source_db.close()

        integrity, foreign_keys = _verify_snapshot(temporary_path)
        if force:
            os.replace(temporary_path, output)
            temporary_path = None
        else:
            try:
                os.link(temporary_path, output)
            except FileExistsError as error:
                raise FileExistsError(
                    f"backup already exists: {output}; pass --force to replace it"
                ) from error
            temporary_path.unlink()
            temporary_path = None
        return {
            "backup": str(output),
            "integrity_check": integrity,
            "foreign_key_violations": len(foreign_keys),
        }
    except sqlite3.Error as error:
        raise ValueError(f"SQLite backup failed: {error}") from error
    finally:
        if temporary_path is not None:
            for candidate in (
                temporary_path,
                Path(f"{temporary_path}-journal"),
                Path(f"{temporary_path}-wal"),
                Path(f"{temporary_path}-shm"),
            ):
                try:
                    candidate.unlink()
                except FileNotFoundError:
                    pass


def _check(errors: list[str], name: str, details: list) -> dict:
    status = "fail" if details else "pass"
    errors.extend(f"{name}: {detail}" for detail in details)
    return {"status": status, "details": details}


def _invalid_date(value: object, required: bool) -> bool:
    if value is None:
        return required
    if not isinstance(value, str) or not DATE_PATTERN.fullmatch(value):
        return True
    try:
        date.fromisoformat(value)
    except ValueError:
        return True
    return False


def audit_database(database_path: str | Path) -> dict:
    """Inspect database integrity and provenance invariants without writing."""
    path = Path(database_path)
    errors: list[str] = []
    check_names = (
        "integrity_check",
        "foreign_key_check",
        "application_schema_metadata",
        "stored_dates",
        "candidate_basis_hashes",
    )
    try:
        db = _readonly_connection(path)
    except sqlite3.Error as error:
        message = f"database could not be opened: {error}"
        checks = {
            name: {"status": "fail", "details": [message]}
            for name in check_names
        }
        errors.extend(f"{name}: {message}" for name in check_names)
        return {
            "format": AUDIT_FORMAT,
            "format_version": AUDIT_FORMAT_VERSION,
            "status": "fail",
            "checks": checks,
            "errors": errors,
        }

    checks = {}
    try:
        try:
            integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
            integrity_errors = [] if integrity == ["ok"] else integrity
        except sqlite3.Error as error:
            integrity = []
            integrity_errors = [str(error)]
        checks["integrity_check"] = _check(
            errors, "integrity_check", integrity_errors
        )
        checks["integrity_check"]["result"] = integrity

        try:
            foreign_keys = [
                {
                    "table": row[0],
                    "rowid": row[1],
                    "parent": row[2],
                    "foreign_key_index": row[3],
                }
                for row in db.execute("PRAGMA foreign_key_check")
            ]
            foreign_keys.sort(
                key=lambda item: json.dumps(item, sort_keys=True, default=str)
            )
            foreign_errors = [
                json.dumps(item, sort_keys=True, default=str)
                for item in foreign_keys
            ]
        except sqlite3.Error as error:
            foreign_keys = []
            foreign_errors = [str(error)]
        checks["foreign_key_check"] = _check(
            errors, "foreign_key_check", foreign_errors
        )
        checks["foreign_key_check"]["violations"] = foreign_keys

        metadata_errors = []
        metadata_values = {}
        try:
            metadata_values = {
                row["key"]: row["value"] for row in db.execute(
                    """SELECT key,value FROM app_metadata
                       WHERE key IN ('application_id','schema_version')
                       ORDER BY key"""
                )
            }
            if metadata_values.get("application_id") != APPLICATION_ID:
                metadata_errors.append(
                    f"application_id must be {APPLICATION_ID!r}"
                )
            if metadata_values.get("schema_version") != SCHEMA_VERSION:
                metadata_errors.append(
                    f"schema_version must be {SCHEMA_VERSION!r}"
                )
        except sqlite3.Error as error:
            metadata_errors.append(str(error))
        checks["application_schema_metadata"] = _check(
            errors, "application_schema_metadata", metadata_errors
        )
        checks["application_schema_metadata"]["values"] = metadata_values

        date_errors = []
        date_specs = (
            ("cases", "id", "event_date", False),
            ("sources", "id", "publication_date", False),
            ("sources", "id", "event_date", False),
            ("sources", "id", "access_date", True),
        )
        for table, id_column, column, required in date_specs:
            try:
                rows = db.execute(
                    f"SELECT {id_column},{column} FROM {table} ORDER BY {id_column}"
                )
                for row in rows:
                    value = row[column]
                    if _invalid_date(value, required):
                        date_errors.append({
                            "table": table,
                            "id": row[id_column],
                            "column": column,
                            "value": value,
                        })
            except sqlite3.Error as error:
                date_errors.append({
                    "table": table,
                    "column": column,
                    "error": str(error),
                })
        date_errors.sort(
            key=lambda item: (
                item["table"], item["column"], str(item.get("id", "")),
                str(item.get("value", "")), str(item.get("error", "")),
            )
        )
        date_details = [
            json.dumps(item, sort_keys=True, default=str) for item in date_errors
        ]
        checks["stored_dates"] = _check(errors, "stored_dates", date_details)
        checks["stored_dates"]["invalid_dates"] = date_errors

        basis_errors = []
        try:
            rows = db.execute(
                """SELECT id,basis_json,basis_sha256 FROM candidate_links
                   ORDER BY id"""
            )
            for row in rows:
                try:
                    basis = json.loads(row["basis_json"])
                    canonical = json.dumps(
                        basis, sort_keys=True, ensure_ascii=False
                    )
                    expected = hashlib.sha256(
                        canonical.encode("utf-8")
                    ).hexdigest()
                except (json.JSONDecodeError, TypeError, UnicodeError) as error:
                    basis_errors.append({
                        "candidate_id": row["id"],
                        "error": f"invalid evidence basis: {error}",
                    })
                    continue
                if expected != row["basis_sha256"]:
                    basis_errors.append({
                        "candidate_id": row["id"],
                        "error": "evidence basis SHA-256 does not match",
                    })
        except sqlite3.Error as error:
            basis_errors.append({"error": str(error)})
        basis_errors.sort(
            key=lambda item: (
                str(item.get("candidate_id", "")), str(item.get("error", ""))
            )
        )
        basis_details = [
            json.dumps(item, sort_keys=True) for item in basis_errors
        ]
        checks["candidate_basis_hashes"] = _check(
            errors, "candidate_basis_hashes", basis_details
        )
        checks["candidate_basis_hashes"]["invalid_candidates"] = basis_errors
    finally:
        db.close()

    return {
        "format": AUDIT_FORMAT,
        "format_version": AUDIT_FORMAT_VERSION,
        "status": "fail" if errors else "pass",
        "checks": checks,
        "errors": errors,
    }
