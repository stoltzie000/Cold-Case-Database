"""Validated, transactional import for exported Cold Case dossiers."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from coldcase.export import DOSSIER_FORMAT, DOSSIER_FORMAT_VERSION
from coldcase.store import CLAIM_TYPES, DATE_PATTERN, SOURCE_RELATIONS

MAX_DOSSIER_BYTES = 10 * 1024 * 1024
CLAIM_STATUSES = {"unreviewed", "accepted", "contested", "rejected", "withdrawn"}
CANDIDATE_STATUSES = {"pending", "accepted", "rejected"}
CANDIDATE_KINDS = {
    "shared_source", "text_overlap", "shared_source_and_text_overlap",
}
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
CASE_FIELDS = {
    "id", "title", "description", "jurisdiction", "event_date", "created_at",
}
CLAIM_FIELDS = {
    "claim_id", "case_id", "case_title", "statement", "claim_type", "status",
    "created_at", "sources",
}
SOURCE_FIELDS = {
    "source_id", "title", "publisher", "url", "publication_date", "event_date",
    "access_date", "archive_url", "sha256", "notes", "created_at", "relation",
    "passage",
}
SOURCE_RECORD_FIELDS = (
    "id", "title", "publisher", "url", "publication_date", "event_date",
    "access_date", "archive_url", "sha256", "notes", "created_at",
)
CANDIDATE_FIELDS = {
    "id", "claim_a_id", "claim_b_id", "kind", "basis_sha256",
    "algorithm_version", "status", "reviewer_rationale", "created_at",
    "reviewed_at", "evidence_basis", "claim_a", "claim_b",
}
REVIEW_FIELDS = {
    "id", "object_type", "object_id", "action", "rationale", "actor",
    "created_at",
}
REVIEW_ACTIONS = {
    "case": {"created"},
    "source": {"created"},
    "claim": {
        "created", "source_linked", "accepted", "contested", "rejected",
        "withdrawn",
    },
    "candidate_link": {"accepted", "rejected"},
}
RECORD_TABLES = {
    "cases": ("cases", ("id",)),
    "sources": ("sources", ("id",)),
    "claims": ("claims", ("id",)),
    "claim_sources": ("claim_sources", ("claim_id", "source_id", "relation")),
    "review_history": ("review_events", ("id",)),
}


def _object(value: Any, fields: set[str], label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    missing = fields - value.keys()
    extra = value.keys() - fields
    if missing or extra:
        details = []
        if missing:
            details.append(f"missing fields: {', '.join(sorted(missing))}")
        if extra:
            details.append(f"unsupported fields: {', '.join(sorted(extra))}")
        raise ValueError(f"{label} has invalid structure ({'; '.join(details)})")
    return value


def _string(value: Any, label: str, allow_empty: bool = True) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ValueError(f"{label} must be {'a non-empty' if not allow_empty else 'a'} string")
    return value


def _identifier(value: Any, label: str) -> str:
    identifier = _string(value, label, allow_empty=False)
    try:
        parsed = uuid.UUID(identifier)
    except (ValueError, AttributeError) as error:
        raise ValueError(f"{label} must be a canonical UUID") from error
    if str(parsed) != identifier:
        raise ValueError(f"{label} must be a canonical lowercase UUID")
    return identifier


def _date(value: Any, label: str, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not DATE_PATTERN.fullmatch(value):
        raise ValueError(f"{label} must use YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{label} must be a valid YYYY-MM-DD date") from error
    return value


def _timestamp(value: Any, label: str, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be an ISO 8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{label} must be an ISO 8601 timestamp") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return value


def _http_url(value: Any, label: str, optional: bool = False) -> str:
    url = _string(value, label, allow_empty=optional)
    if not url and optional:
        return url
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{label} must be an absolute http(s) URL")
    if parsed.username or parsed.password:
        raise ValueError(f"{label} must not contain credentials")
    try:
        parsed.port
    except ValueError as error:
        raise ValueError(f"{label} has an invalid port") from error
    return url


def _source_record(source: dict) -> dict:
    return {
        "id": source["source_id"],
        **{
            field: source[field]
            for field in SOURCE_RECORD_FIELDS
            if field != "id"
        },
    }


def _validate_source(
    value: Any, label: str
) -> tuple[dict, dict]:
    source = _object(value, SOURCE_FIELDS, label)
    _identifier(source["source_id"], f"{label}.source_id")
    _string(source["title"], f"{label}.title", allow_empty=False)
    _string(source["publisher"], f"{label}.publisher")
    _http_url(source["url"], f"{label}.url")
    _date(source["publication_date"], f"{label}.publication_date", optional=True)
    _date(source["event_date"], f"{label}.event_date", optional=True)
    _date(source["access_date"], f"{label}.access_date")
    _http_url(source["archive_url"], f"{label}.archive_url", optional=True)
    digest = _string(source["sha256"], f"{label}.sha256")
    if digest and not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(f"{label}.sha256 must be 64 lowercase hexadecimal characters or empty")
    _string(source["notes"], f"{label}.notes")
    _timestamp(source["created_at"], f"{label}.created_at")
    relation = _string(source["relation"], f"{label}.relation", allow_empty=False)
    if relation not in SOURCE_RELATIONS:
        raise ValueError(f"{label}.relation is unsupported")
    _string(source["passage"], f"{label}.passage")
    record = _source_record(source)
    edge = {
        "claim_id": None,
        "source_id": source["source_id"],
        "relation": relation,
        "passage": source["passage"],
    }
    return record, edge


def _validate_claim(value: Any, label: str) -> dict:
    claim = _object(value, CLAIM_FIELDS, label)
    _identifier(claim["claim_id"], f"{label}.claim_id")
    _identifier(claim["case_id"], f"{label}.case_id")
    _string(claim["case_title"], f"{label}.case_title", allow_empty=False)
    _string(claim["statement"], f"{label}.statement", allow_empty=False)
    claim_type = _string(claim["claim_type"], f"{label}.claim_type",
                         allow_empty=False)
    if claim_type not in CLAIM_TYPES:
        raise ValueError(f"{label}.claim_type is unsupported")
    status = _string(claim["status"], f"{label}.status", allow_empty=False)
    if status not in CLAIM_STATUSES:
        raise ValueError(f"{label}.status is unsupported")
    _timestamp(claim["created_at"], f"{label}.created_at")
    if not isinstance(claim["sources"], list):
        raise ValueError(f"{label}.sources must be an array")
    validated_sources = []
    seen_edges = set()
    for index, value in enumerate(claim["sources"]):
        source_record, edge = _validate_source(value, f"{label}.sources[{index}]")
        edge["claim_id"] = claim["claim_id"]
        edge_key = (edge["source_id"], edge["relation"])
        if edge_key in seen_edges:
            raise ValueError(f"{label}.sources contains a duplicate source relation")
        seen_edges.add(edge_key)
        validated_sources.append({
            "source_id": source_record["id"],
            **{
                field: source_record[field]
                for field in SOURCE_RECORD_FIELDS
                if field != "id"
            },
            "relation": edge["relation"],
            "passage": edge["passage"],
        })
    validated_sources.sort(key=lambda source: (source["source_id"], source["relation"]))
    return {
        "claim_id": claim["claim_id"],
        "case_id": claim["case_id"],
        "case_title": claim["case_title"],
        "statement": claim["statement"],
        "claim_type": claim_type,
        "status": status,
        "created_at": claim["created_at"],
        "sources": validated_sources,
    }


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def validate_dossier(value: Any) -> dict:
    """Validate the complete supported dossier and normalize stable ordering."""
    root = _object(
        value,
        {
            "format", "format_version", "case", "claims",
            "candidate_links", "review_history",
        },
        "dossier",
    )
    if root["format"] != DOSSIER_FORMAT:
        raise ValueError(f"dossier format must be {DOSSIER_FORMAT!r}")
    if type(root["format_version"]) is not int or root["format_version"] != DOSSIER_FORMAT_VERSION:
        raise ValueError(
            f"unsupported dossier format_version {root['format_version']!r}; "
            f"expected {DOSSIER_FORMAT_VERSION}"
        )

    case = _object(root["case"], CASE_FIELDS, "dossier.case")
    _identifier(case["id"], "dossier.case.id")
    _string(case["title"], "dossier.case.title", allow_empty=False)
    _string(case["description"], "dossier.case.description")
    _string(case["jurisdiction"], "dossier.case.jurisdiction")
    _date(case["event_date"], "dossier.case.event_date", optional=True)
    _timestamp(case["created_at"], "dossier.case.created_at")
    if not isinstance(root["claims"], list):
        raise ValueError("dossier.claims must be an array")
    if not isinstance(root["candidate_links"], list):
        raise ValueError("dossier.candidate_links must be an array")
    if not isinstance(root["review_history"], list):
        raise ValueError("dossier.review_history must be an array")

    claims_by_id: dict[str, dict] = {}
    source_records: dict[str, dict] = {}
    claim_sources: dict[tuple[str, str, str], dict] = {}

    def collect_claim(claim: dict, label: str, top_level: bool) -> None:
        if claim["case_id"] == case["id"] and claim["case_title"] != case["title"]:
            raise ValueError(f"{label}.case_title does not match dossier.case.title")
        for source in claim["sources"]:
            source_record = {
                field: source["source_id"] if field == "id" else source[field]
                for field in SOURCE_RECORD_FIELDS
            }
            existing_source = source_records.get(source_record["id"])
            if existing_source is not None and existing_source != source_record:
                raise ValueError(
                    f"{label} contains inconsistent definitions for source "
                    f"{source_record['id']}"
                )
            source_records[source_record["id"]] = source_record
            if top_level:
                edge = {
                    "claim_id": claim["claim_id"],
                    "source_id": source_record["id"],
                    "relation": source["relation"],
                    "passage": source["passage"],
                }
                key = (edge["claim_id"], edge["source_id"], edge["relation"])
                if key in claim_sources:
                    raise ValueError(f"{label} contains a duplicate source relation")
                claim_sources[key] = edge

    for index, item in enumerate(root["claims"]):
        label = f"dossier.claims[{index}]"
        claim = _validate_claim(item, label)
        if claim["case_id"] != case["id"] or claim["case_title"] != case["title"]:
            raise ValueError(f"{label} must belong to dossier.case")
        if claim["claim_id"] in claims_by_id:
            raise ValueError(f"{label} duplicates claim ID {claim['claim_id']}")
        claims_by_id[claim["claim_id"]] = claim
        collect_claim(claim, label, top_level=True)

    candidates_by_id: dict[str, dict] = {}
    candidate_signatures = set()
    for index, item in enumerate(root["candidate_links"]):
        label = f"dossier.candidate_links[{index}]"
        candidate = _object(item, CANDIDATE_FIELDS, label)
        _identifier(candidate["id"], f"{label}.id")
        claim_a_id = _identifier(candidate["claim_a_id"], f"{label}.claim_a_id")
        claim_b_id = _identifier(candidate["claim_b_id"], f"{label}.claim_b_id")
        if claim_a_id == claim_b_id:
            raise ValueError(f"{label} must reference two different claims")
        kind = _string(candidate["kind"], f"{label}.kind", allow_empty=False)
        if kind not in CANDIDATE_KINDS:
            raise ValueError(f"{label}.kind is unsupported")
        version = _string(candidate["algorithm_version"], f"{label}.algorithm_version",
                          allow_empty=False)
        status = _string(candidate["status"], f"{label}.status",
                         allow_empty=False)
        if status not in CANDIDATE_STATUSES:
            raise ValueError(f"{label}.status is unsupported")
        _string(candidate["reviewer_rationale"], f"{label}.reviewer_rationale")
        _timestamp(candidate["created_at"], f"{label}.created_at")
        _timestamp(candidate["reviewed_at"], f"{label}.reviewed_at", optional=True)
        if status == "pending":
            if candidate["reviewed_at"] is not None or candidate["reviewer_rationale"]:
                raise ValueError(f"{label} has review details for a pending link")
        elif not candidate["reviewed_at"] or not candidate["reviewer_rationale"].strip():
            raise ValueError(f"{label} is reviewed but lacks timestamp or rationale")
        digest = _string(candidate["basis_sha256"], f"{label}.basis_sha256")
        if not SHA256_PATTERN.fullmatch(digest):
            raise ValueError(f"{label}.basis_sha256 must be 64 lowercase hexadecimal characters")

        basis = _object(
            candidate["evidence_basis"], {"shared_sources", "shared_terms"},
            f"{label}.evidence_basis",
        )
        if not isinstance(basis["shared_sources"], list):
            raise ValueError(f"{label}.evidence_basis.shared_sources must be an array")
        if not isinstance(basis["shared_terms"], list):
            raise ValueError(f"{label}.evidence_basis.shared_terms must be an array")
        shared_sources = []
        for source_index, shared in enumerate(basis["shared_sources"]):
            shared_label = f"{label}.evidence_basis.shared_sources[{source_index}]"
            shared = _object(shared, {"source_id", "title", "url"}, shared_label)
            _identifier(shared["source_id"], f"{shared_label}.source_id")
            _string(shared["title"], f"{shared_label}.title", allow_empty=False)
            _http_url(shared["url"], f"{shared_label}.url")
            shared_sources.append(dict(shared))
        if shared_sources != sorted(shared_sources, key=lambda source: source["source_id"]):
            raise ValueError(f"{label}.evidence_basis.shared_sources must be sorted by source_id")
        terms = basis["shared_terms"]
        if any(not isinstance(term, str) or not term for term in terms):
            raise ValueError(f"{label}.evidence_basis.shared_terms must contain non-empty strings")
        if terms != sorted(set(terms)):
            raise ValueError(f"{label}.evidence_basis.shared_terms must be sorted and unique")
        expected_digest = hashlib.sha256(
            _canonical_json(basis).encode("utf-8")
        ).hexdigest()
        if digest != expected_digest:
            raise ValueError(f"{label}.basis_sha256 does not match evidence_basis")

        claim_a = _validate_claim(candidate["claim_a"], f"{label}.claim_a")
        claim_b = _validate_claim(candidate["claim_b"], f"{label}.claim_b")
        if claim_a["claim_id"] != claim_a_id or claim_b["claim_id"] != claim_b_id:
            raise ValueError(f"{label} claim IDs do not match embedded claim details")
        for claim, claim_label in ((claim_a, "claim_a"), (claim_b, "claim_b")):
            known_claim = claims_by_id.get(claim["claim_id"])
            if known_claim is not None and known_claim != claim:
                raise ValueError(
                    f"{label}.{claim_label} conflicts with dossier.claims details"
                )
            collect_claim(claim, f"{label}.{claim_label}", top_level=False)

        normalized = {
            "id": candidate["id"],
            "claim_a_id": claim_a_id,
            "claim_b_id": claim_b_id,
            "kind": kind,
            "basis_sha256": digest,
            "algorithm_version": version,
            "status": status,
            "reviewer_rationale": candidate["reviewer_rationale"],
            "created_at": candidate["created_at"],
            "reviewed_at": candidate["reviewed_at"],
            "evidence_basis": basis,
            "claim_a": claim_a,
            "claim_b": claim_b,
        }
        if normalized["id"] in candidates_by_id:
            raise ValueError(f"{label} duplicates candidate ID {normalized['id']}")
        signature = (
            min(claim_a_id, claim_b_id),
            max(claim_a_id, claim_b_id),
            version,
            digest,
        )
        if signature in candidate_signatures:
            raise ValueError(f"{label} duplicates a candidate-link basis")
        candidate_signatures.add(signature)
        candidates_by_id[normalized["id"]] = normalized

    urls: dict[str, str] = {}
    for source_id, source in source_records.items():
        existing_id = urls.get(source["url"])
        if existing_id is not None and existing_id != source_id:
            raise ValueError(
                f"dossier defines source URL {source['url']!r} under multiple IDs"
            )
        urls[source["url"]] = source_id

    allowed_objects = {
        ("case", case["id"]),
        *(("claim", claim_id) for claim_id in claims_by_id),
        *(("source", source_id) for source_id in {
            source_id for claim in claims_by_id.values()
            for source_id in (item["source_id"] for item in claim["sources"])
        }),
        *(("candidate_link", candidate_id) for candidate_id in candidates_by_id),
    }
    review_events: dict[str, dict] = {}
    for index, item in enumerate(root["review_history"]):
        label = f"dossier.review_history[{index}]"
        event = _object(item, REVIEW_FIELDS, label)
        _identifier(event["id"], f"{label}.id")
        object_type = _string(
            event["object_type"], f"{label}.object_type", allow_empty=False
        )
        if object_type not in REVIEW_ACTIONS:
            raise ValueError(f"{label}.object_type is unsupported")
        _identifier(event["object_id"], f"{label}.object_id")
        if (event["object_type"], event["object_id"]) not in allowed_objects:
            raise ValueError(f"{label} references an object outside this dossier")
        action = _string(event["action"], f"{label}.action", allow_empty=False)
        if action not in REVIEW_ACTIONS[object_type]:
            raise ValueError(f"{label}.action is unsupported for its object type")
        _string(event["rationale"], f"{label}.rationale")
        _string(event["actor"], f"{label}.actor", allow_empty=False)
        _timestamp(event["created_at"], f"{label}.created_at")
        if event["id"] in review_events:
            raise ValueError(f"{label} duplicates review-event ID {event['id']}")
        review_events[event["id"]] = dict(event)

    return {
        "case": dict(case),
        "claims": [claims_by_id[key] for key in sorted(claims_by_id)],
        "sources": [source_records[key] for key in sorted(source_records)],
        "claim_sources": [
            claim_sources[key] for key in sorted(claim_sources)
        ],
        "candidate_links": [
            candidates_by_id[key] for key in sorted(candidates_by_id)
        ],
        "review_history": [
            review_events[key]
            for key in sorted(
                review_events,
                key=lambda event_id: (
                    review_events[event_id]["created_at"], event_id
                ),
            )
        ],
    }


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"unsupported JSON constant: {value}")


def load_dossier(path: str | Path) -> dict:
    """Read at most the configured byte limit and validate before returning."""
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_DOSSIER_BYTES + 1)
    except OSError as error:
        raise ValueError(f"could not read dossier file: {error}") from error
    if len(raw) > MAX_DOSSIER_BYTES:
        raise ValueError(f"dossier exceeds the {MAX_DOSSIER_BYTES}-byte size limit")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f"invalid dossier JSON: {error}") from error
    return validate_dossier(value)


def _readonly_database(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _check_database_identity(db: sqlite3.Connection) -> None:
    values = {
        row["key"]: row["value"] for row in db.execute(
            """SELECT key,value FROM app_metadata
               WHERE key IN ('application_id','schema_version')"""
        )
    }
    if values.get("application_id") != "cold-case":
        raise ValueError("target database is not a Cold Case database")
    if values.get("schema_version") != "1":
        raise ValueError("target database has an unsupported schema version")


def _database_claim(db: sqlite3.Connection, claim_id: str) -> dict | None:
    row = db.execute(
        """SELECT c.id AS claim_id,c.case_id,k.title AS case_title,
                  c.statement,c.claim_type,c.status,c.created_at
           FROM claims c JOIN cases k ON k.id=c.case_id WHERE c.id=?""",
        (claim_id,),
    ).fetchone()
    if row is None:
        return None
    claim = dict(row)
    claim["sources"] = [
        {
            "source_id": source["source_id"],
            "title": source["title"],
            "publisher": source["publisher"],
            "url": source["url"],
            "publication_date": source["publication_date"],
            "event_date": source["event_date"],
            "access_date": source["access_date"],
            "archive_url": source["archive_url"],
            "sha256": source["sha256"],
            "notes": source["notes"],
            "created_at": source["created_at"],
            "relation": source["relation"],
            "passage": source["passage"],
        }
        for source in db.execute(
            """SELECT s.id AS source_id,s.title,s.publisher,s.url,s.publication_date,
                      s.event_date,s.access_date,s.archive_url,s.sha256,s.notes,
                      s.created_at,
                      cs.relation,cs.passage
               FROM claim_sources cs JOIN sources s ON s.id=cs.source_id
               WHERE cs.claim_id=? ORDER BY s.id,cs.relation""",
            (claim_id,),
        )
    ]
    return claim


def _entity(
    kind: str, table: str, key_fields: tuple[str, ...], values: dict
) -> dict:
    return {
        "kind": kind,
        "table": table,
        "key_fields": key_fields,
        "values": values,
    }


def _row_for(db: sqlite3.Connection, entity: dict) -> dict | None:
    values = entity["values"]
    keys = entity["key_fields"]
    where = " AND ".join(f"{key}=?" for key in keys)
    row = db.execute(
        f"SELECT {','.join(values)} FROM {entity['table']} WHERE {where}",
        tuple(values[key] for key in keys),
    ).fetchone()
    return dict(row) if row is not None else None


def _conflict(kind: str, identifier: str, reason: str) -> dict:
    return {"kind": kind, "id": identifier, "reason": reason}


def _classify_records(
    db: sqlite3.Connection, records: list[dict]
) -> tuple[dict[str, dict[str, int]], list[dict], list[dict]]:
    counts = {
        category: {"to_add": 0, "already_present_identical": 0}
        for category in RECORD_TABLES
    }
    additions: list[dict] = []
    conflicts: list[dict] = []
    for entity in records:
        values = entity["values"]
        kind = entity["kind"]
        current = _row_for(db, entity)
        identifier = "/".join(str(values[field]) for field in entity["key_fields"])
        if current is None:
            if entity["table"] == "sources":
                duplicate_url = db.execute(
                    "SELECT id FROM sources WHERE url=?", (values["url"],)
                ).fetchone()
                if duplicate_url is not None:
                    conflicts.append(_conflict(
                        kind, identifier,
                        f"source URL already belongs to ID {duplicate_url['id']}",
                    ))
                    entity["state"] = "conflict"
                    continue
            additions.append(entity)
            counts[entity["category"]]["to_add"] += 1
            entity["state"] = "add"
        elif current == values:
            counts[entity["category"]]["already_present_identical"] += 1
            entity["state"] = "identical"
        else:
            conflicts.append(_conflict(kind, identifier, "existing ID has different content"))
            entity["state"] = "conflict"
    return counts, additions, conflicts


def _record_entities(dossier: dict) -> list[dict]:
    case = dossier["case"]
    entities = [
        _entity("case", "cases", ("id",), case),
    ]
    entities[0]["category"] = "cases"
    for source in dossier["sources"]:
        entity = _entity("source", "sources", ("id",), source)
        entity["category"] = "sources"
        entities.append(entity)
    for claim in dossier["claims"]:
        values = {
            "id": claim["claim_id"],
            "case_id": claim["case_id"],
            "statement": claim["statement"],
            "claim_type": claim["claim_type"],
            "status": claim["status"],
            "created_at": claim["created_at"],
        }
        entity = _entity("claim", "claims", ("id",), values)
        entity["category"] = "claims"
        entities.append(entity)
    for edge in dossier["claim_sources"]:
        entity = _entity("claim source", "claim_sources",
                         ("claim_id", "source_id", "relation"), edge)
        entity["category"] = "claim_sources"
        entities.append(entity)
    entities.sort(
        key=lambda entity: (
            entity["category"],
            "/".join(str(entity["values"][key]) for key in entity["key_fields"]),
        )
    )
    return entities


def _candidate_values(candidate: dict) -> dict:
    return {
        "id": candidate["id"],
        "claim_a_id": candidate["claim_a_id"],
        "claim_b_id": candidate["claim_b_id"],
        "kind": candidate["kind"],
        "basis_json": _canonical_json(candidate["evidence_basis"]),
        "basis_sha256": candidate["basis_sha256"],
        "algorithm_version": candidate["algorithm_version"],
        "status": candidate["status"],
        "reviewer_rationale": candidate["reviewer_rationale"],
        "created_at": candidate["created_at"],
        "reviewed_at": candidate["reviewed_at"],
    }


def _claim_available(
    db: sqlite3.Connection,
    claim: dict,
    top_level_claims: dict[str, dict],
    record_states: dict[tuple[str, str], str],
) -> tuple[bool, str]:
    claim_id = claim["claim_id"]
    top_level = top_level_claims.get(claim_id)
    if top_level is None:
        existing = _database_claim(db, claim_id)
        if existing is None:
            return False, f"claim {claim_id} is missing"
        if existing != claim:
            return False, f"claim {claim_id} does not match dossier details"
        return True, ""

    if top_level != claim:
        return False, f"claim {claim_id} does not match dossier details"
    if record_states.get(("claims", claim_id)) == "conflict":
        return False, f"claim {claim_id} has a conflicting ID"
    if record_states.get(("cases", claim["case_id"])) == "conflict":
        return False, f"case {claim['case_id']} has a conflicting ID"
    existing = _database_claim(db, claim_id)
    if existing is not None:
        if existing != claim:
            return False, f"claim {claim_id} does not match dossier details"
        return True, ""
    for source in claim["sources"]:
        if record_states.get(("sources", source["source_id"])) == "conflict":
            return False, f"source {source['source_id']} has a conflicting ID"
    return True, ""


def _classify_candidates(
    db: sqlite3.Connection,
    dossier: dict,
    record_states: dict[tuple[str, str], str],
) -> tuple[dict[str, int], list[dict], list[dict], list[dict], set[str]]:
    counts = {
        "to_add": 0,
        "already_present_identical": 0,
        "skipped_missing_or_mismatched_counterparts": 0,
    }
    additions = []
    conflicts = []
    skipped = []
    available_candidate_ids = set()
    top_level_claims = {claim["claim_id"]: claim for claim in dossier["claims"]}

    for candidate in dossier["candidate_links"]:
        candidate_id = candidate["id"]
        values = _candidate_values(candidate)
        existing = db.execute(
            "SELECT * FROM candidate_links WHERE id=?", (candidate_id,)
        ).fetchone()
        candidate_entity = _entity(
            "candidate link", "candidate_links", ("id",), values
        )
        candidate_entity["category"] = "candidate_links"
        if existing is not None and dict(existing) != values:
            conflicts.append(_conflict(
                "candidate link", candidate_id, "existing ID has different content"
            ))
            candidate_entity["state"] = "conflict"

        available = True
        unavailable_reasons = []
        for claim in (candidate["claim_a"], candidate["claim_b"]):
            is_available, reason = _claim_available(
                db, claim, top_level_claims, record_states
            )
            if not is_available:
                available = False
                unavailable_reasons.append(reason)
        if not available:
            counts["skipped_missing_or_mismatched_counterparts"] += 1
            skipped.append({
                "candidate_link_id": candidate_id,
                "reason": "; ".join(sorted(set(unavailable_reasons))),
            })
            continue
        if candidate_entity.get("state") == "conflict":
            continue

        if existing is not None:
            counts["already_present_identical"] += 1
            candidate_entity["state"] = "identical"
        else:
            duplicate = db.execute(
                """SELECT id FROM candidate_links
                   WHERE claim_a_id=? AND claim_b_id=? AND algorithm_version=?
                     AND basis_sha256=?""",
                (values["claim_a_id"], values["claim_b_id"],
                 values["algorithm_version"], values["basis_sha256"]),
            ).fetchone()
            if duplicate is not None:
                conflicts.append(_conflict(
                    "candidate link", candidate_id,
                    f"same claim pair and basis already stored as ID {duplicate['id']}",
                ))
                candidate_entity["state"] = "conflict"
                continue
            counts["to_add"] += 1
            additions.append(candidate_entity)
            candidate_entity["state"] = "add"
        available_candidate_ids.add(candidate_id)

    return counts, additions, conflicts, skipped, available_candidate_ids


def _report(
    mode: str,
    record_counts: dict,
    candidate_counts: dict,
    skipped: list[dict],
    conflicts: list[dict],
) -> dict:
    conflicts.sort(key=lambda item: (item["kind"], item["id"], item["reason"]))
    skipped.sort(key=lambda item: (item["candidate_link_id"], item["reason"]))
    record_to_add = {
        category: value["to_add"] for category, value in record_counts.items()
    }
    record_identical = {
        category: value["already_present_identical"]
        for category, value in record_counts.items()
    }
    record_to_add["total"] = sum(record_to_add.values())
    record_identical["total"] = sum(record_identical.values())
    status = "conflict" if conflicts else ("preview" if mode == "preview" else "applied")
    return {
        "format": "cold-case-import-report",
        "format_version": 1,
        "mode": mode,
        "status": status,
        "counts": {
            "records_to_add": record_to_add,
            "records_already_present_identical": record_identical,
            "candidate_links_to_add": candidate_counts["to_add"],
            "candidate_links_already_present_identical":
                candidate_counts["already_present_identical"],
            "candidate_links_skipped_missing_or_mismatched_counterparts":
                candidate_counts["skipped_missing_or_mismatched_counterparts"],
            "conflicts": len(conflicts),
        },
        "skipped_candidate_links": skipped,
        "conflict_details": conflicts,
    }


def _insert_entities(db: sqlite3.Connection, additions: list[dict]) -> None:
    table_order = {
        "cases": 0,
        "sources": 1,
        "claims": 2,
        "claim_sources": 3,
        "candidate_links": 4,
        "review_events": 5,
    }
    for entity in sorted(
        additions, key=lambda item: (table_order[item["table"]], item["kind"])
    ):
        values = entity["values"]
        columns = tuple(values)
        placeholders = ",".join("?" for _ in columns)
        db.execute(
            f"INSERT INTO {entity['table']} ({','.join(columns)}) "
            f"VALUES ({placeholders})",
            tuple(values[column] for column in columns),
        )


def import_dossier(
    database_path: str | Path, input_path: str | Path, apply: bool = False
) -> dict:
    """Preview or transactionally apply a fully validated dossier."""
    dossier = load_dossier(input_path)
    path = Path(database_path)
    if not path.is_file():
        raise ValueError(f"target database does not exist: {path}")

    mode = "apply" if apply else "preview"
    if apply:
        try:
            db = sqlite3.connect(path, timeout=10)
        except sqlite3.Error as error:
            raise ValueError(f"could not open target database: {error}") from error
        db.row_factory = sqlite3.Row
    else:
        try:
            db = _readonly_database(path)
        except sqlite3.Error as error:
            raise ValueError(f"could not open target database read-only: {error}") from error

    try:
        if apply:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("BEGIN IMMEDIATE")
        _check_database_identity(db)
        records = _record_entities(dossier)
        record_counts, record_additions, record_conflicts = _classify_records(
            db, records
        )
        record_states = {
            (entity["category"], str(entity["values"][entity["key_fields"][0]])):
                entity["state"]
            for entity in records
        }
        candidate_counts, candidate_additions, candidate_conflicts, skipped, eligible = (
            _classify_candidates(db, dossier, record_states)
        )
        conflicts = record_conflicts + candidate_conflicts

        event_additions = []
        event_records = []
        for event in dossier["review_history"]:
            if (
                event["object_type"] == "candidate_link"
                and event["object_id"] not in eligible
            ):
                continue
            entity = _entity("review event", "review_events", ("id",), event)
            entity["category"] = "review_history"
            event_records.append(entity)
        event_counts, event_additions, event_conflicts = _classify_records(
            db, event_records
        )
        record_counts["review_history"] = event_counts["review_history"]
        record_additions.extend(event_additions)
        conflicts.extend(event_conflicts)
        record_counts = {
            key: record_counts[key]
            for key in (
                "cases", "sources", "claims", "claim_sources", "review_history"
            )
        }
        report = _report(mode, record_counts, candidate_counts, skipped, conflicts)

        if apply and conflicts:
            db.rollback()
            return report
        if apply:
            try:
                _insert_entities(db, record_additions + candidate_additions)
                db.commit()
            except sqlite3.Error as error:
                db.rollback()
                raise ValueError(f"import failed; transaction rolled back: {error}") from error
            report["status"] = "applied"
        return report
    except Exception:
        if apply:
            db.rollback()
        raise
    finally:
        db.close()
