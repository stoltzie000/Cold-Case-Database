"""Cold Case SQLite storage with source provenance and review history."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

CLAIM_TYPES = {
    "reported_fact", "official_conclusion", "lead", "hypothesis",
    "counterevidence",
}
SOURCE_RELATIONS = {"supports", "contradicts", "contextualizes"}
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONITOR_INTERVAL_KEY = "monitor_interval_hours"
SCHEMA = """
CREATE TABLE IF NOT EXISTS app_metadata (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    jurisdiction TEXT NOT NULL DEFAULT '', event_date TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, publisher TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL, publication_date TEXT, event_date TEXT, access_date TEXT NOT NULL,
    archive_url TEXT NOT NULL DEFAULT '', sha256 TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id),
    statement TEXT NOT NULL,
    claim_type TEXT NOT NULL CHECK (claim_type IN
      ('reported_fact','official_conclusion','lead','hypothesis','counterevidence')),
    status TEXT NOT NULL DEFAULT 'unreviewed' CHECK (status IN
      ('unreviewed','accepted','contested','rejected','withdrawn')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claim_sources (
    claim_id TEXT NOT NULL REFERENCES claims(id),
    source_id TEXT NOT NULL REFERENCES sources(id),
    relation TEXT NOT NULL CHECK (relation IN
      ('supports','contradicts','contextualizes')),
    passage TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (claim_id, source_id, relation)
);
CREATE TABLE IF NOT EXISTS review_events (
    id TEXT PRIMARY KEY, object_type TEXT NOT NULL, object_id TEXT NOT NULL,
    action TEXT NOT NULL, rationale TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'local-user', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidate_links (
    id TEXT PRIMARY KEY,
    claim_a_id TEXT NOT NULL REFERENCES claims(id),
    claim_b_id TEXT NOT NULL REFERENCES claims(id),
    kind TEXT NOT NULL, basis_json TEXT NOT NULL, basis_sha256 TEXT NOT NULL,
    algorithm_version TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending','accepted','rejected')),
    reviewer_rationale TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    reviewed_at TEXT,
    UNIQUE(claim_a_id, claim_b_id, algorithm_version, basis_sha256)
);
CREATE TABLE IF NOT EXISTS feeds (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
    keywords_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
      CHECK (enabled IN (0,1)), created_at TEXT NOT NULL, last_checked_at TEXT
);
CREATE TABLE IF NOT EXISTS feed_entries (
    id TEXT PRIMARY KEY, feed_id TEXT NOT NULL REFERENCES feeds(id),
    entry_key TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL,
    title TEXT NOT NULL, url TEXT NOT NULL, published_text TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '', matched_terms_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK (status IN ('pending','reviewed','dismissed')),
    reviewer_rationale TEXT NOT NULL DEFAULT '', first_seen_at TEXT NOT NULL,
    reviewed_at TEXT,
    UNIQUE(feed_id, entry_key, snapshot_sha256)
);
CREATE TABLE IF NOT EXISTS monitor_runs (
    id TEXT PRIMARY KEY, feed_id TEXT NOT NULL REFERENCES feeds(id),
    status TEXT NOT NULL CHECK (status IN ('success','error')),
    items_seen INTEGER NOT NULL, new_hits INTEGER NOT NULL,
    error_type TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_claims_case ON claims(case_id);
CREATE INDEX IF NOT EXISTS idx_candidate_links_status ON candidate_links(status, created_at);
CREATE INDEX IF NOT EXISTS idx_feed_entries_status ON feed_entries(status, first_seen_at);
CREATE TRIGGER IF NOT EXISTS review_events_no_update
BEFORE UPDATE ON review_events BEGIN
  SELECT RAISE(ABORT, 'review events are immutable');
END;
CREATE TRIGGER IF NOT EXISTS review_events_no_delete
BEFORE DELETE ON review_events BEGIN
  SELECT RAISE(ABORT, 'review events are immutable');
END;
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def validate_date(value: str | None, field: str) -> str | None:
    if value in (None, ""):
        return None
    if not DATE_PATTERN.fullmatch(value):
        raise ValueError(f"{field} must use YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{field} must be a valid YYYY-MM-DD date") from error
    return value


def validate_http_url(value: str, field: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{field} must be an absolute http(s) URL")
    if parsed.username or parsed.password:
        raise ValueError(f"{field} must not contain credentials")
    try:
        parsed.port
    except ValueError as error:
        raise ValueError(f"{field} has an invalid port") from error
    return value


class Store:
    """One local Cold Case database; refuses databases bound to another app."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = (
            Path(path) if path else
            Path.home() / ".cold-case-database" / "cold-case.sqlite3"
        )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 10000")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def initialize(self) -> None:
        with self.connect() as db:
            tables = db.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'"""
            ).fetchall()
            if tables:
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_metadata'"
                ).fetchone()
                if not exists:
                    raise ValueError("existing database is not a Cold Case database")
                row = db.execute(
                    "SELECT value FROM app_metadata WHERE key='application_id'"
                ).fetchone()
                if not row or row["value"] != "cold-case":
                    raise ValueError("database is not a Cold Case database")
            db.executescript(SCHEMA)
            db.execute(
                "INSERT OR IGNORE INTO app_metadata(key,value) VALUES('application_id','cold-case')"
            )
            db.execute(
                "INSERT OR IGNORE INTO app_metadata(key,value) VALUES('schema_version','1')"
            )

    @staticmethod
    def _event(
        db: sqlite3.Connection,
        object_type: str,
        object_id: str,
        action: str,
        rationale: str = "",
    ) -> None:
        db.execute(
            """INSERT INTO review_events
               (id, object_type, object_id, action, rationale, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (str(uuid.uuid4()), object_type, object_id, action, rationale, utc_now()),
        )

    def add_case(
        self,
        title: str,
        description: str = "",
        jurisdiction: str = "",
        event_date: str | None = None,
    ) -> str:
        self.initialize()
        if not title.strip():
            raise ValueError("title is required")
        event_date = validate_date(event_date, "event_date")
        case_id = str(uuid.uuid4())
        with self.connect() as db:
            db.execute(
                """INSERT INTO cases
                   (id,title,description,jurisdiction,event_date,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (case_id, title.strip(), description.strip(), jurisdiction.strip(),
                 event_date, utc_now()),
            )
            self._event(db, "case", case_id, "created")
        return case_id

    def add_source(
        self,
        title: str,
        url: str,
        publisher: str = "",
        publication_date: str | None = None,
        event_date: str | None = None,
        access_date: str | None = None,
        archive_url: str = "",
        sha256: str = "",
        notes: str = "",
    ) -> str:
        self.initialize()
        validate_http_url(url, "url")
        if archive_url:
            validate_http_url(archive_url, "archive_url")
        if not title.strip():
            raise ValueError("title is required")
        publication_date = validate_date(publication_date, "publication_date")
        event_date = validate_date(event_date, "event_date")
        access_date = validate_date(access_date, "access_date") or datetime.now(
            timezone.utc
        ).date().isoformat()
        if sha256 and not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            raise ValueError("sha256 must contain exactly 64 hexadecimal characters")
        source_id = str(uuid.uuid4())
        with self.connect() as db:
            db.execute(
                """INSERT INTO sources
                   (id,title,publisher,url,publication_date,event_date,access_date,
                    archive_url,sha256,notes,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (source_id, title.strip(), publisher.strip(), url, publication_date,
                 event_date, access_date, archive_url, sha256.lower(), notes.strip(),
                 utc_now()),
            )
            self._event(db, "source", source_id, "created")
        return source_id

    def add_claim(self, case_id: str, statement: str, claim_type: str) -> str:
        self.initialize()
        if claim_type not in CLAIM_TYPES:
            raise ValueError(f"claim_type must be one of: {', '.join(sorted(CLAIM_TYPES))}")
        if not statement.strip():
            raise ValueError("statement is required")
        claim_id = str(uuid.uuid4())
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM cases WHERE id=?", (case_id,)).fetchone():
                raise ValueError("case_id does not exist in this database")
            db.execute(
                """INSERT INTO claims
                   (id,case_id,statement,claim_type,status,created_at)
                   VALUES (?,?,?,?,'unreviewed',?)""",
                (claim_id, case_id, statement.strip(), claim_type, utc_now()),
            )
            self._event(db, "claim", claim_id, "created")
        return claim_id

    def link_source(
        self, claim_id: str, source_id: str, relation: str, passage: str = ""
    ) -> None:
        self.initialize()
        if relation not in SOURCE_RELATIONS:
            raise ValueError(f"relation must be one of: {', '.join(sorted(SOURCE_RELATIONS))}")
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM claims WHERE id=?", (claim_id,)).fetchone():
                raise ValueError("claim_id does not exist in this database")
            if not db.execute("SELECT 1 FROM sources WHERE id=?", (source_id,)).fetchone():
                raise ValueError("source_id does not exist in this database")
            try:
                db.execute(
                    """INSERT INTO claim_sources(claim_id,source_id,relation,passage)
                       VALUES (?,?,?,?)""",
                    (claim_id, source_id, relation, passage.strip()),
                )
            except sqlite3.IntegrityError as error:
                raise ValueError("that source relation is already linked to this claim") from error
            self._event(
                db, "claim", claim_id, "source_linked",
                json.dumps({"source_id": source_id, "relation": relation}),
            )

    def review_claim(self, claim_id: str, status: str, rationale: str) -> None:
        self.initialize()
        if status not in {"accepted", "contested", "rejected", "withdrawn"}:
            raise ValueError("status must be accepted, contested, rejected, or withdrawn")
        if not rationale.strip():
            raise ValueError("review rationale is required")
        with self.connect() as db:
            claim = db.execute(
                "SELECT status FROM claims WHERE id=?", (claim_id,)
            ).fetchone()
            if not claim:
                raise ValueError("claim was not found in this database")
            if not db.execute(
                "SELECT 1 FROM claim_sources WHERE claim_id=? LIMIT 1", (claim_id,)
            ).fetchone():
                raise ValueError("link at least one source before reviewing a claim")
            db.execute("UPDATE claims SET status=? WHERE id=?", (status, claim_id))
            self._event(db, "claim", claim_id, status, rationale.strip())

    def _source_rows(self, db: sqlite3.Connection, claim_id: str) -> list[dict]:
        return [
            dict(row) for row in db.execute(
                """SELECT s.*,cs.relation,cs.passage FROM claim_sources cs
                   JOIN sources s ON s.id=cs.source_id
                   WHERE cs.claim_id=? ORDER BY s.publication_date,s.title""",
                (claim_id,),
            )
        ]

    def show_case(self, case_id: str) -> dict:
        self.initialize()
        with self.connect() as db:
            case = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
            if not case:
                raise ValueError("case_id does not exist in this database")
            result = dict(case)
            result["claims"] = []
            object_ids = {case_id}
            for row in db.execute(
                "SELECT * FROM claims WHERE case_id=? ORDER BY created_at", (case_id,)
            ):
                claim = dict(row)
                object_ids.add(claim["id"])
                claim["sources"] = self._source_rows(db, claim["id"])
                object_ids.update(source["id"] for source in claim["sources"])
                result["claims"].append(claim)
            marks = ",".join("?" for _ in object_ids)
            result["review_events"] = [
                dict(row) for row in db.execute(
                    f"""SELECT object_type,object_id,action,rationale,actor,created_at
                        FROM review_events WHERE object_id IN ({marks})
                        ORDER BY created_at,id""",
                    tuple(object_ids),
                )
            ]
            return result

    def inference_corpus(self) -> list[dict]:
        self.initialize()
        with self.connect() as db:
            rows = db.execute(
                """SELECT c.id AS claim_id,c.case_id,k.title AS case_title,
                          c.statement,c.claim_type,c.status,
                          s.id AS source_id,s.title,s.url,s.publication_date,
                          s.event_date,s.access_date,cs.relation,cs.passage
                   FROM claims c JOIN cases k ON k.id=c.case_id
                   JOIN claim_sources cs ON cs.claim_id=c.id
                   JOIN sources s ON s.id=cs.source_id
                   WHERE c.status IN ('accepted','contested')
                   ORDER BY c.id,s.id,cs.relation"""
            ).fetchall()
            claims: dict[str, dict] = {}
            for row in rows:
                claim = claims.setdefault(row["claim_id"], {
                    "claim_id": row["claim_id"],
                    "case_id": row["case_id"],
                    "case_title": row["case_title"],
                    "statement": row["statement"],
                    "claim_type": row["claim_type"],
                    "status": row["status"],
                    "sources": [],
                })
                claim["sources"].append({
                    "source_id": row["source_id"],
                    "title": row["title"],
                    "url": row["url"],
                    "publication_date": row["publication_date"],
                    "event_date": row["event_date"],
                    "access_date": row["access_date"],
                    "relation": row["relation"],
                    "passage": row["passage"],
                })
            return list(claims.values())

    def save_candidate_links(
        self, suggestions: list[dict], algorithm_version: str
    ) -> list[dict]:
        self.initialize()
        if not algorithm_version.strip():
            raise ValueError("algorithm_version is required")
        saved = []
        with self.connect() as db:
            for suggestion in suggestions:
                claim_ids = sorted((
                    suggestion["claim_a"]["claim_id"],
                    suggestion["claim_b"]["claim_id"],
                ))
                basis_json = json.dumps(
                    suggestion["basis"], sort_keys=True, ensure_ascii=False
                )
                basis_hash = hashlib.sha256(basis_json.encode("utf-8")).hexdigest()
                db.execute(
                    """INSERT OR IGNORE INTO candidate_links
                       (id,claim_a_id,claim_b_id,kind,basis_json,basis_sha256,
                        algorithm_version,created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (str(uuid.uuid4()), claim_ids[0], claim_ids[1],
                     suggestion["kind"], basis_json, basis_hash,
                     algorithm_version, utc_now()),
                )
                row = db.execute(
                    """SELECT * FROM candidate_links
                       WHERE claim_a_id=? AND claim_b_id=? AND algorithm_version=?
                         AND basis_sha256=?""",
                    (*claim_ids, algorithm_version, basis_hash),
                ).fetchone()
                item = dict(row)
                item["basis"] = json.loads(item.pop("basis_json"))
                saved.append(item)
        return saved

    def list_candidate_links(
        self, limit: int = 100, status: str | None = None
    ) -> list[dict]:
        self.initialize()
        if not 1 <= limit <= 500:
            raise ValueError("limit must be from 1 to 500")
        if status and status not in {"pending", "accepted", "rejected"}:
            raise ValueError("invalid candidate-link status")
        query = "SELECT * FROM candidate_links"
        params: tuple = ()
        if status:
            query += " WHERE status=?"
            params = (status,)
        query += " ORDER BY created_at DESC LIMIT ?"
        params += (limit,)
        with self.connect() as db:
            result = []
            for row in db.execute(query, params):
                item = dict(row)
                item["basis"] = json.loads(item.pop("basis_json"))
                result.append(item)
            return result

    def review_candidate_link(
        self, candidate_id: str, status: str, rationale: str
    ) -> None:
        self.initialize()
        if status not in {"accepted", "rejected"}:
            raise ValueError("status must be accepted or rejected")
        if not rationale.strip():
            raise ValueError("review rationale is required")
        with self.connect() as db:
            cursor = db.execute(
                """UPDATE candidate_links SET status=?,reviewer_rationale=?,reviewed_at=?
                   WHERE id=?""",
                (status, rationale.strip(), utc_now(), candidate_id),
            )
            if cursor.rowcount == 0:
                raise ValueError("candidate link was not found in this database")
            self._event(db, "candidate_link", candidate_id, status, rationale.strip())

    def add_feed(self, name: str, url: str, keywords: list[str]) -> str:
        self.initialize()
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or not parsed.hostname
            or parsed.username or parsed.password
        ):
            raise ValueError("feed URL must be absolute HTTPS without credentials")
        try:
            port = parsed.port
        except ValueError as error:
            raise ValueError("feed URL has an invalid port") from error
        if port not in (None, 443):
            raise ValueError("feed URL must use the standard HTTPS port")
        cleaned = list(dict.fromkeys(
            term.strip() for term in keywords if term.strip()
        ))
        if not name.strip() or not cleaned:
            raise ValueError("feed name and at least one keyword are required")
        feed_id = str(uuid.uuid4())
        try:
            with self.connect() as db:
                db.execute(
                    """INSERT INTO feeds(id,name,url,keywords_json,created_at)
                       VALUES(?,?,?,?,?)""",
                    (feed_id, name.strip(), url, json.dumps(cleaned), utc_now()),
                )
        except sqlite3.IntegrityError as error:
            raise ValueError("that feed URL is already registered") from error
        return feed_id

    def list_feeds(self) -> list[dict]:
        self.initialize()
        with self.connect() as db:
            result = []
            for row in db.execute("SELECT * FROM feeds WHERE enabled=1 ORDER BY name"):
                item = dict(row)
                item["keywords"] = json.loads(item.pop("keywords_json"))
                result.append(item)
            return result

    def set_monitor_interval(self, interval_hours: float) -> None:
        if not 1 <= interval_hours <= 168:
            raise ValueError("interval_hours must be between 1 and 168")
        self.initialize()
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO app_metadata(key,value) VALUES(?,?)",
                (MONITOR_INTERVAL_KEY, str(interval_hours)),
            )

    def get_monitor_interval(self) -> float:
        self.initialize()
        with self.connect() as db:
            row = db.execute(
                "SELECT value FROM app_metadata WHERE key=?",
                (MONITOR_INTERVAL_KEY,),
            ).fetchone()
            return float(row["value"]) if row else 24.0

    def save_feed_entry(self, feed_id: str, entry: dict, matched_terms: list[str]) -> str | None:
        self.initialize()
        identity = entry["guid"].strip() or entry["url"]
        canonical = json.dumps(
            {**entry, "matched_terms": sorted(matched_terms)},
            sort_keys=True, ensure_ascii=False,
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        hit_id = str(uuid.uuid4())
        with self.connect() as db:
            cursor = db.execute(
                """INSERT OR IGNORE INTO feed_entries
                   (id,feed_id,entry_key,snapshot_sha256,title,url,published_text,
                    summary,matched_terms_json,first_seen_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (hit_id, feed_id, identity, digest, entry["title"], entry["url"],
                 entry["published_text"], entry["summary"],
                 json.dumps(matched_terms), utc_now()),
            )
            if not cursor.rowcount:
                return None
            self._event(db, "feed_entry", hit_id, "discovered")
        return hit_id

    def record_monitor_run(
        self, feed_id: str, status: str, items_seen: int, new_hits: int,
        error_type: str, started_at: str,
    ) -> None:
        finished_at = utc_now()
        with self.connect() as db:
            db.execute(
                """INSERT INTO monitor_runs
                   (id,feed_id,status,items_seen,new_hits,error_type,started_at,finished_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (str(uuid.uuid4()), feed_id, status, items_seen, new_hits,
                 error_type, started_at, finished_at),
            )
            db.execute("UPDATE feeds SET last_checked_at=? WHERE id=?",
                       (finished_at, feed_id))

    def list_feed_entries(
        self, limit: int = 50, status: str | None = None
    ) -> list[dict]:
        self.initialize()
        if not 1 <= limit <= 500:
            raise ValueError("limit must be from 1 to 500")
        if status and status not in {"pending", "reviewed", "dismissed"}:
            raise ValueError("invalid hit status")
        query = """SELECT h.*,f.name AS feed_name FROM feed_entries h
                   JOIN feeds f ON f.id=h.feed_id"""
        params: tuple = ()
        if status:
            query += " WHERE h.status=?"
            params = (status,)
        query += " ORDER BY h.first_seen_at DESC LIMIT ?"
        params += (limit,)
        with self.connect() as db:
            result = []
            for row in db.execute(query, params):
                item = dict(row)
                item["matched_terms"] = json.loads(item.pop("matched_terms_json"))
                result.append(item)
            return result

    def review_feed_entry(self, hit_id: str, status: str, rationale: str) -> None:
        self.initialize()
        if status not in {"reviewed", "dismissed"}:
            raise ValueError("status must be reviewed or dismissed")
        if not rationale.strip():
            raise ValueError("review rationale is required")
        with self.connect() as db:
            cursor = db.execute(
                """UPDATE feed_entries SET status=?,reviewer_rationale=?,reviewed_at=?
                   WHERE id=?""",
                (status, rationale.strip(), utc_now(), hit_id),
            )
            if not cursor.rowcount:
                raise ValueError("feed hit was not found in this database")
            self._event(db, "feed_entry", hit_id, status, rationale.strip())
