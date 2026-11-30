import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coldcase import analysis, monitor
from coldcase.cli import main
from coldcase.export import read_case_dossier
from coldcase.maintenance import audit_database, backup_database
from coldcase.monitor import FeedMonitor, parse_feed
from coldcase.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return (FIXTURES / name).read_bytes()


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "cold.sqlite3")
        self.store.initialize()

    def tearDown(self):
        self.temp.cleanup()

    def make_reviewed_claim(self, case_title, statement, source_id):
        case_id = self.store.add_case(case_title)
        claim_id = self.store.add_claim(case_id, statement, "reported_fact")
        self.store.link_source(claim_id, source_id, "supports", "Checked passage")
        self.store.review_claim(claim_id, "accepted", "Checked against source")
        return claim_id

    def export_case_file(self, case_id, output):
        with patch("sys.stdout", io.StringIO()):
            main([
                "export-case", "--db", str(self.store.path),
                "--case-id", case_id, "--output", str(output),
            ])

    def test_database_bound_to_another_application_is_refused(self):
        foreign_path = Path(self.temp.name) / "foreign.sqlite3"
        db = sqlite3.connect(foreign_path)
        try:
            db.execute(
                "CREATE TABLE app_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO app_metadata(key,value) VALUES('application_id','other-app')"
            )
            db.commit()
        finally:
            db.close()
        with self.assertRaisesRegex(ValueError, "not a Cold Case database"):
            Store(foreign_path).initialize()

    def test_source_dates_are_stored_as_distinct_fields(self):
        source_id = self.store.add_source(
            "Archive item", "https://records.example.test/item",
            publication_date="2001-02-03", event_date="1998-04-12",
            access_date="2026-11-29",
        )
        case_id = self.store.add_case("Unsolved case", event_date="1998-04-12")
        claim_id = self.store.add_claim(case_id, "Reported event", "reported_fact")
        self.store.link_source(claim_id, source_id, "contextualizes")

        result = self.store.show_case(case_id)
        source = result["claims"][0]["sources"][0]
        self.assertEqual(source["publication_date"], "2001-02-03")
        self.assertEqual(source["event_date"], "1998-04-12")
        self.assertEqual(source["access_date"], "2026-11-29")

    def test_claim_reviews_require_sources_and_preserve_event_history(self):
        case_id = self.store.add_case("Case")
        claim_id = self.store.add_claim(case_id, "A documented statement", "lead")
        with self.assertRaisesRegex(ValueError, "at least one source"):
            self.store.review_claim(claim_id, "accepted", "Checked")

        source_id = self.store.add_source(
            "Public archive", "https://records.example.test/archive"
        )
        self.store.link_source(claim_id, source_id, "contradicts", "Passage")
        self.store.review_claim(claim_id, "contested", "Needs corroboration")
        self.store.review_claim(claim_id, "accepted", "Second review checked source")

        result = self.store.show_case(case_id)
        claim = result["claims"][0]
        events = [
            event for event in result["review_events"]
            if event["object_id"] == claim_id
        ]
        self.assertEqual(claim["status"], "accepted")
        self.assertEqual([event["action"] for event in events],
                         ["created", "source_linked", "contested", "accepted"])

    def test_candidate_review_never_changes_claim_status(self):
        source_id = self.store.add_source(
            "Shared archive", "https://records.example.test/archive"
        )
        first = self.make_reviewed_claim(
            "Case A", "Witness reports a vehicle near the riverside market", source_id
        )
        second = self.make_reviewed_claim(
            "Case B", "Witness reports a vehicle near the riverside station", source_id
        )
        suggestions = analysis.suggest_links(self.store.inference_corpus())
        candidate = self.store.save_candidate_links(
            suggestions, analysis.ALGORITHM_VERSION
        )[0]
        self.assertEqual(candidate["status"], "pending")
        self.assertEqual(candidate["algorithm_version"], "lexical-overlap-v1")
        self.assertEqual(
            candidate["basis"]["shared_sources"][0]["source_id"], source_id
        )

        self.store.review_candidate_link(
            candidate["id"], "rejected", "Same source, unrelated report details"
        )
        statuses = {
            claim["claim_id"]: claim["status"]
            for claim in self.store.inference_corpus()
        }
        self.assertEqual(statuses, {first: "accepted", second: "accepted"})
        reviewed = self.store.list_candidate_links(status="rejected")[0]
        self.assertEqual(
            reviewed["reviewer_rationale"], "Same source, unrelated report details"
        )
        self.assertEqual(
            suggestions[0]["basis"]["shared_terms"],
            ["near", "reports", "riverside", "vehicle", "witness"],
        )

    def test_cli_can_review_a_candidate(self):
        source_id = self.store.add_source(
            "Shared archive", "https://records.example.test/archive"
        )
        self.make_reviewed_claim(
            "Case A", "A shared archive describes one documented incident", source_id
        )
        self.make_reviewed_claim(
            "Case B", "A shared archive describes another documented incident", source_id
        )
        candidate = self.store.save_candidate_links(
            analysis.suggest_links(self.store.inference_corpus()),
            analysis.ALGORITHM_VERSION,
        )[0]
        output = io.StringIO()
        with patch("sys.stdout", output):
            main([
                "review-link", "--db", str(self.store.path),
                "--candidate-id", candidate["id"], "--status", "accepted",
                "--rationale", "Retained for further source review",
            ])
        self.assertEqual(json.loads(output.getvalue())["status"], "accepted")

    def test_export_contains_case_provenance_counterpart_and_reviews(self):
        source_id = self.store.add_source(
            "Shared archive",
            "https://records.example.test/archive",
            publisher="Records Office",
            publication_date="2001-02-03",
            event_date="1998-04-12",
            access_date="2026-11-29",
        )
        case_id = self.store.add_case(
            "Case A", "Case description", "County, State", "1998-04-12"
        )
        claim_id = self.store.add_claim(
            case_id, "A sourced event in Case A", "reported_fact"
        )
        self.store.link_source(claim_id, source_id, "supports", "Relevant passage")
        self.store.review_claim(claim_id, "accepted", "Checked the cited passage")

        other_case_id = self.store.add_case("Case B", jurisdiction="Another County")
        other_claim_id = self.store.add_claim(
            other_case_id, "A related event described in Case B", "lead"
        )
        self.store.link_source(other_claim_id, source_id, "contextualizes", "Context")
        self.store.review_claim(other_claim_id, "contested", "Needs more corroboration")
        suggestion = analysis.suggest_links(self.store.inference_corpus())[0]
        candidate = self.store.save_candidate_links(
            [suggestion], analysis.ALGORITHM_VERSION
        )[0]
        self.store.review_candidate_link(
            candidate["id"], "rejected", "Shared archive does not link the events"
        )

        dossier = read_case_dossier(self.store.path, case_id)
        self.assertEqual(dossier["format"], "cold-case-dossier")
        self.assertEqual(dossier["format_version"], 2)
        self.assertEqual(dossier["case"]["title"], "Case A")
        self.assertEqual(dossier["case"]["jurisdiction"], "County, State")
        self.assertEqual(dossier["claims"][0]["claim_id"], claim_id)
        source = dossier["claims"][0]["sources"][0]
        self.assertEqual(source["publication_date"], "2001-02-03")
        self.assertEqual(source["event_date"], "1998-04-12")
        self.assertEqual(source["access_date"], "2026-11-29")
        self.assertEqual(source["relation"], "supports")
        self.assertEqual(source["passage"], "Relevant passage")
        self.assertEqual(len(dossier["candidate_links"]), 1)
        exported_candidate = dossier["candidate_links"][0]
        self.assertEqual(exported_candidate["id"], candidate["id"])
        self.assertEqual(exported_candidate["algorithm_version"], "lexical-overlap-v1")
        self.assertEqual(exported_candidate["status"], "rejected")
        self.assertEqual(
            exported_candidate["reviewer_rationale"],
            "Shared archive does not link the events",
        )
        self.assertEqual(
            exported_candidate["evidence_basis"]["shared_sources"][0]["source_id"],
            source_id,
        )
        counterpart = next(
            claim for claim in (
                exported_candidate["claim_a"], exported_candidate["claim_b"]
            )
            if claim["claim_id"] == other_claim_id
        )
        self.assertEqual(counterpart["case_title"], "Case B")
        self.assertEqual(counterpart["status"], "contested")
        actions = {event["action"] for event in dossier["review_history"]}
        self.assertIn("accepted", actions)
        self.assertIn("rejected", actions)

    def test_export_order_and_serialization_are_deterministic(self):
        source_ids = [
            self.store.add_source(
                title, f"https://records.example.test/{index}"
            )
            for index, title in enumerate(("Source B", "Source A"))
        ]
        case_id = self.store.add_case("Ordered case")
        claim_ids = []
        for index, source_id in enumerate(source_ids):
            claim_id = self.store.add_claim(
                case_id, f"Claim {index}", "reported_fact"
            )
            self.store.link_source(claim_id, source_id, "supports")
            self.store.review_claim(claim_id, "accepted", "Reviewed")
            claim_ids.append(claim_id)

        first = read_case_dossier(self.store.path, case_id)
        second = read_case_dossier(self.store.path, case_id)
        first_json = json.dumps(first, ensure_ascii=False, sort_keys=True, indent=2)
        second_json = json.dumps(second, ensure_ascii=False, sort_keys=True, indent=2)
        self.assertEqual(first_json, second_json)
        self.assertEqual(
            [claim["claim_id"] for claim in first["claims"]], sorted(claim_ids)
        )
        self.assertEqual(
            [source["source_id"] for source in first["claims"][0]["sources"]],
            sorted(source["source_id"] for source in first["claims"][0]["sources"]),
        )

    def test_export_missing_case_id_fails(self):
        with self.assertRaisesRegex(ValueError, "case_id does not exist"):
            read_case_dossier(self.store.path, "missing-case")

    def test_export_refuses_overwrite_unless_force_is_given(self):
        case_id = self.store.add_case("Export case")
        output = Path(self.temp.name) / "dossier.json"
        output.write_text("keep this file", encoding="utf-8")

        error = io.StringIO()
        with patch("sys.stderr", error), self.assertRaises(SystemExit) as result:
            main([
                "export-case", "--db", str(self.store.path), "--case-id", case_id,
                "--output", str(output),
            ])
        self.assertEqual(result.exception.code, 2)
        self.assertIn("pass --force", error.getvalue())
        self.assertEqual(output.read_text(encoding="utf-8"), "keep this file")

        with patch("sys.stdout", io.StringIO()):
            main([
                "export-case", "--db", str(self.store.path), "--case-id", case_id,
                "--output", str(output), "--force",
            ])
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["case"]["title"],
                         "Export case")
        self.assertEqual(
            sorted(path.name for path in Path(self.temp.name).iterdir()),
            ["cold.sqlite3", "dossier.json"],
        )

    def test_export_does_not_mutate_database(self):
        case_id = self.store.add_case("Read-only export")
        before = self.store.path.read_bytes()
        with patch("sys.stdout", io.StringIO()):
            main([
                "export-case", "--db", str(self.store.path),
                "--case-id", case_id,
                "--output", str(Path(self.temp.name) / "read-only.json"),
            ])
        after = self.store.path.read_bytes()
        self.assertEqual(after, before)

    def test_backup_creates_verified_reopenable_snapshot(self):
        case_id = self.store.add_case("Backup case")
        output = Path(self.temp.name) / "backup.sqlite3"
        with patch("sys.stdout", io.StringIO()) as stdout:
            main([
                "backup", "--db", str(self.store.path), "--output", str(output),
            ])

        report = json.loads(stdout.getvalue())
        self.assertEqual(report["integrity_check"], ["ok"])
        self.assertEqual(report["foreign_key_violations"], 0)
        backup = sqlite3.connect(output)
        try:
            self.assertEqual(
                backup.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
            self.assertEqual(
                backup.execute("SELECT id FROM cases").fetchone()[0], case_id
            )
        finally:
            backup.close()

    def test_backup_refuses_overwrite_without_force_and_replaces_with_force(self):
        self.store.add_case("Backup case")
        output = Path(self.temp.name) / "backup.sqlite3"
        backup_database(self.store.path, output)
        before = output.read_bytes()

        with self.assertRaisesRegex(FileExistsError, "pass --force"):
            backup_database(self.store.path, output)
        self.assertEqual(output.read_bytes(), before)

        backup_database(self.store.path, output, force=True)
        verified = sqlite3.connect(output)
        try:
            self.assertEqual(
                verified.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
        finally:
            verified.close()

    def test_backup_rejects_source_as_destination(self):
        with self.assertRaisesRegex(ValueError, "differ from the source"):
            backup_database(self.store.path, self.store.path)

    def test_backup_rejects_invalid_database_and_cleans_temporary_file(self):
        database = sqlite3.connect(self.store.path)
        try:
            database.execute("PRAGMA foreign_keys=OFF")
            database.execute(
                """INSERT INTO claims
                   (id,case_id,statement,claim_type,status,created_at)
                   VALUES ('orphan','missing-case','Orphan claim','lead',
                           'unreviewed','2026-01-01T00:00:00+00:00')"""
            )
            database.commit()
        finally:
            database.close()
        output = Path(self.temp.name) / "invalid-backup.sqlite3"

        with self.assertRaisesRegex(ValueError, "foreign-key check failed"):
            backup_database(self.store.path, output)
        self.assertFalse(output.exists())
        self.assertEqual(
            sorted(path.name for path in Path(self.temp.name).iterdir()),
            ["cold.sqlite3"],
        )

    def test_audit_passes_without_modifying_database(self):
        self.store.add_case("Audit case")
        before = self.store.path.read_bytes()
        report = audit_database(self.store.path)
        after = self.store.path.read_bytes()

        self.assertEqual(report["status"], "pass")
        self.assertTrue(all(
            check["status"] == "pass" for check in report["checks"].values()
        ))
        self.assertEqual(before, after)

    def test_audit_cli_reports_corrupted_stored_data_and_fails(self):
        source_id = self.store.add_source(
            "Shared archive", "https://records.example.test/archive"
        )
        first = self.make_reviewed_claim(
            "Case A", "Witness reports a vehicle near the riverside market",
            source_id,
        )
        second = self.make_reviewed_claim(
            "Case B", "Witness reports a vehicle near the riverside station",
            source_id,
        )
        candidate = self.store.save_candidate_links(
            analysis.suggest_links(self.store.inference_corpus()),
            analysis.ALGORITHM_VERSION,
        )[0]
        database = sqlite3.connect(self.store.path)
        try:
            database.execute(
                "UPDATE cases SET event_date='not-a-date' WHERE id=("
                "SELECT case_id FROM claims WHERE id=?)",
                (first,),
            )
            database.execute(
                "UPDATE candidate_links SET basis_sha256=? WHERE id=?",
                ("0" * 64, candidate["id"]),
            )
            database.commit()
        finally:
            database.close()

        stdout = io.StringIO()
        with patch("sys.stdout", stdout), self.assertRaises(SystemExit) as result:
            main(["audit", "--db", str(self.store.path)])

        report = json.loads(stdout.getvalue())
        self.assertEqual(result.exception.code, 1)
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["checks"]["stored_dates"]["status"], "fail")
        self.assertEqual(
            report["checks"]["candidate_basis_hashes"]["status"], "fail"
        )
        self.assertNotEqual(first, second)

    def test_import_export_preview_apply_and_reimport_are_idempotent(self):
        source_id = self.store.add_source(
            "Round-trip source",
            "https://records.example.test/round-trip",
            publication_date="2001-02-03",
            event_date="1998-04-12",
            access_date="2026-11-29",
        )
        case_id = self.store.add_case(
            "Round-trip case", "Preserved case", "County, State", "1998-04-12"
        )
        claim_id = self.store.add_claim(
            case_id, "A source-backed event", "reported_fact"
        )
        self.store.link_source(claim_id, source_id, "supports", "Source passage")
        self.store.review_claim(claim_id, "accepted", "Checked the source")
        dossier_path = Path(self.temp.name) / "round-trip.json"
        self.export_case_file(case_id, dossier_path)

        target = Store(Path(self.temp.name) / "target.sqlite3")
        target.initialize()
        before = target.path.read_bytes()
        output = io.StringIO()
        with patch("sys.stdout", output):
            main([
                "import-case", "--db", str(target.path), "--input",
                str(dossier_path),
            ])
        preview = json.loads(output.getvalue())
        self.assertEqual(preview["mode"], "preview")
        self.assertEqual(preview["status"], "preview")
        self.assertGreater(preview["counts"]["records_to_add"]["total"], 0)
        self.assertEqual(target.path.read_bytes(), before)

        output = io.StringIO()
        with patch("sys.stdout", output):
            main([
                "import-case", "--db", str(target.path), "--input",
                str(dossier_path), "--apply",
            ])
        applied = json.loads(output.getvalue())
        self.assertEqual(applied["status"], "applied")
        imported = target.show_case(case_id)
        self.assertEqual(imported["claims"][0]["id"], claim_id)
        self.assertEqual(
            imported["claims"][0]["sources"][0]["access_date"], "2026-11-29"
        )
        dossier = json.loads(dossier_path.read_text(encoding="utf-8"))
        self.assertEqual(
            imported["claims"][0]["sources"][0]["created_at"],
            dossier["claims"][0]["sources"][0]["created_at"],
        )
        database = sqlite3.connect(target.path)
        try:
            imported_event_ids = {
                row[0] for row in database.execute("SELECT id FROM review_events")
            }
        finally:
            database.close()
        self.assertEqual(
            imported_event_ids,
            {event["id"] for event in dossier["review_history"]},
        )

        output = io.StringIO()
        with patch("sys.stdout", output):
            main([
                "import-case", "--db", str(target.path), "--input",
                str(dossier_path), "--apply",
            ])
        repeated = json.loads(output.getvalue())
        self.assertEqual(repeated["status"], "applied")
        self.assertEqual(repeated["counts"]["records_to_add"]["total"], 0)
        self.assertGreater(
            repeated["counts"]["records_already_present_identical"]["total"], 0
        )

    def test_import_skips_candidate_with_missing_counterpart_claim(self):
        source_id = self.store.add_source(
            "Shared archive", "https://records.example.test/shared"
        )
        case_a = self.store.add_case("Import Case A")
        claim_a = self.store.add_claim(
            case_a, "Witness reports a vehicle near the riverside market",
            "reported_fact",
        )
        self.store.link_source(claim_a, source_id, "supports", "Passage A")
        self.store.review_claim(claim_a, "accepted", "Checked")
        claim_b = self.make_reviewed_claim(
            "Import Case B",
            "Witness reports a vehicle near the riverside station",
            source_id,
        )
        self.store.save_candidate_links(
            analysis.suggest_links(self.store.inference_corpus()),
            analysis.ALGORITHM_VERSION,
        )
        dossier_path = Path(self.temp.name) / "case-a.json"
        self.export_case_file(case_a, dossier_path)
        target = Store(Path(self.temp.name) / "target.sqlite3")
        target.initialize()

        output = io.StringIO()
        with patch("sys.stdout", output):
            main([
                "import-case", "--db", str(target.path), "--input",
                str(dossier_path), "--apply",
            ])
        report = json.loads(output.getvalue())
        self.assertEqual(
            report["counts"][
                "candidate_links_skipped_missing_or_mismatched_counterparts"
            ],
            1,
        )
        db = sqlite3.connect(target.path)
        try:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM candidate_links").fetchone()[0], 0
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM claims WHERE id=?", (claim_b,))
                .fetchone()[0],
                0,
            )
        finally:
            db.close()

    def test_import_candidate_when_counterpart_is_already_present(self):
        source_id = self.store.add_source(
            "Shared archive", "https://records.example.test/shared"
        )
        case_a = self.store.add_case("Import Case A")
        claim_a = self.store.add_claim(
            case_a, "Witness reports a vehicle near the riverside market",
            "reported_fact",
        )
        self.store.link_source(claim_a, source_id, "supports", "Passage A")
        self.store.review_claim(claim_a, "accepted", "Checked A")
        case_b = self.store.add_case("Import Case B")
        claim_b = self.store.add_claim(
            case_b, "Witness reports a vehicle near the riverside station",
            "reported_fact",
        )
        self.store.link_source(claim_b, source_id, "contextualizes", "Passage B")
        self.store.review_claim(claim_b, "contested", "Needs corroboration")
        candidate = self.store.save_candidate_links(
            analysis.suggest_links(self.store.inference_corpus()),
            analysis.ALGORITHM_VERSION,
        )[0]
        self.store.review_candidate_link(
            candidate["id"], "accepted", "Retained for further research"
        )
        target = Store(Path(self.temp.name) / "target.sqlite3")
        target.initialize()

        dossier_b = Path(self.temp.name) / "case-b.json"
        self.export_case_file(case_b, dossier_b)
        with patch("sys.stdout", io.StringIO()):
            main([
                "import-case", "--db", str(target.path), "--input", str(dossier_b),
                "--apply",
            ])
        dossier_a = Path(self.temp.name) / "case-a.json"
        self.export_case_file(case_a, dossier_a)
        output = io.StringIO()
        with patch("sys.stdout", output):
            main([
                "import-case", "--db", str(target.path), "--input", str(dossier_a),
                "--apply",
            ])
        report = json.loads(output.getvalue())
        self.assertEqual(report["counts"]["candidate_links_to_add"], 1)
        imported = target.list_candidate_links(status="accepted")
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]["id"], candidate["id"])

    def test_import_conflicting_id_aborts_without_partial_writes(self):
        source_id = self.store.add_source(
            "Conflict source", "https://records.example.test/conflict"
        )
        case_id = self.store.add_case("Original case")
        claim_id = self.store.add_claim(case_id, "Original claim", "lead")
        self.store.link_source(claim_id, source_id, "supports", "Passage")
        dossier_path = Path(self.temp.name) / "conflict.json"
        self.export_case_file(case_id, dossier_path)
        target = Store(Path(self.temp.name) / "target.sqlite3")
        target.initialize()
        database = sqlite3.connect(target.path)
        try:
            database.execute(
                """INSERT INTO cases(id,title,description,jurisdiction,event_date,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (case_id, "Different case", "", "", None, "2026-01-01T00:00:00+00:00"),
            )
            database.commit()
        finally:
            database.close()
        before = target.path.read_bytes()

        output = io.StringIO()
        with patch("sys.stdout", output), self.assertRaises(SystemExit) as result:
            main([
                "import-case", "--db", str(target.path), "--input",
                str(dossier_path), "--apply",
            ])
        report = json.loads(output.getvalue())
        self.assertEqual(result.exception.code, 2)
        self.assertEqual(report["status"], "conflict")
        self.assertEqual(report["counts"]["conflicts"], 1)
        self.assertEqual(target.path.read_bytes(), before)
        db = sqlite3.connect(target.path)
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM claims").fetchone()[0], 0)
        finally:
            db.close()

    def test_import_rejects_malformed_unsupported_and_bad_basis_dossiers(self):
        valid_case = self.store.add_case("Validation case")
        basic_dossier = read_case_dossier(self.store.path, valid_case)
        malformed = Path(self.temp.name) / "malformed.json"
        unsupported = Path(self.temp.name) / "unsupported.json"
        invalid_basis = Path(self.temp.name) / "invalid-basis.json"
        malformed.write_text('{"format":', encoding="utf-8")
        unsupported_data = dict(basic_dossier)
        unsupported_data["format_version"] = 999
        unsupported.write_text(json.dumps(unsupported_data), encoding="utf-8")

        source_id = self.store.add_source(
            "Hash source", "https://records.example.test/hash"
        )
        case_b = self.store.add_case("Hash counterpart")
        claim_a = self.store.add_claim(
            valid_case, "Witness reports a vehicle near the riverside market",
            "reported_fact",
        )
        self.store.link_source(claim_a, source_id, "supports", "A passage")
        self.store.review_claim(claim_a, "accepted", "Checked")
        claim_b = self.store.add_claim(
            case_b, "Witness reports a vehicle near the riverside station",
            "reported_fact",
        )
        self.store.link_source(claim_b, source_id, "supports", "B passage")
        self.store.review_claim(claim_b, "accepted", "Checked")
        self.store.save_candidate_links(
            analysis.suggest_links(self.store.inference_corpus()),
            analysis.ALGORITHM_VERSION,
        )
        complete = read_case_dossier(self.store.path, valid_case)
        complete["candidate_links"][0]["basis_sha256"] = "0" * 64
        invalid_basis.write_text(json.dumps(complete), encoding="utf-8")

        for path, message in (
            (malformed, "invalid dossier JSON"),
            (unsupported, "unsupported dossier format_version"),
            (invalid_basis, "basis_sha256 does not match"),
        ):
            stderr = io.StringIO()
            with self.subTest(path=path.name), patch("sys.stderr", stderr), \
                    self.assertRaises(SystemExit) as result:
                main([
                    "import-case", "--db", str(self.store.path),
                    "--input", str(path),
                ])
            self.assertEqual(result.exception.code, 2)
            self.assertIn(message, stderr.getvalue())


class FeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "cold.sqlite3")
        self.store.initialize()
        self.store.add_feed(
            "Archive feed", "https://records.example.test/feed.xml", ["amber"]
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_run_forever_runs_immediately_then_sleeps_before_next_run(self):
        watcher = FeedMonitor(self.store)
        events = []
        run_count = 0

        def run_once():
            nonlocal run_count
            run_count += 1
            events.append(("run", run_count))
            return {"run": run_count}

        with patch.object(watcher, "run_once", side_effect=run_once), patch(
            "coldcase.monitor.time.sleep",
            side_effect=lambda seconds: events.append(("sleep", seconds)),
        ) as sleep:
            runs = watcher.run_forever(1.5)
            self.assertEqual(next(runs), {"run": 1})
            self.assertEqual(events, [("run", 1)])
            sleep.assert_not_called()

            self.assertEqual(next(runs), {"run": 2})
            self.assertEqual(events, [("run", 1), ("sleep", 5400), ("run", 2)])
            runs.close()

    def test_run_forever_rejects_intervals_outside_bounds(self):
        watcher = FeedMonitor(self.store)
        for interval in (0, 169):
            with self.subTest(interval=interval), patch.object(
                watcher, "run_once"
            ) as run_once, patch("coldcase.monitor.time.sleep") as sleep:
                runs = watcher.run_forever(interval)
                with self.assertRaisesRegex(ValueError, "between 1 and 168"):
                    next(runs)
                run_once.assert_not_called()
                sleep.assert_not_called()

    def test_monitor_interval_persists_and_is_used_by_loop_default(self):
        output = io.StringIO()
        with patch("sys.stdout", output):
            main([
                "schedule-monitor", "--db", str(self.store.path),
                "--interval-hours", "12",
            ])
        self.assertEqual(self.store.get_monitor_interval(), 12.0)

        watcher = FeedMonitor(self.store)
        with patch("coldcase.cli.FeedMonitor", return_value=watcher), \
                patch.object(watcher, "run_forever", return_value=iter([])) as run_forever, \
                patch("sys.stdout", io.StringIO()):
            main(["monitor", "--db", str(self.store.path), "--loop"])
        run_forever.assert_called_once_with(12.0)

    def test_monitor_interval_defaults_to_one_day(self):
        self.assertEqual(self.store.get_monitor_interval(), 24.0)

    def test_duplicate_snapshot_is_suppressed_and_changed_entry_is_saved(self):
        with patch(
            "coldcase.monitor.fetch_feed",
            side_effect=[
                fixture("rss_initial.xml"),
                fixture("rss_initial.xml"),
                fixture("rss_changed.xml"),
            ],
        ):
            watcher = FeedMonitor(self.store)
            first = watcher.run_once()
            repeated = watcher.run_once()
            changed = watcher.run_once()
        self.assertEqual(first["feeds"][0]["new_hits"], 1)
        self.assertEqual(repeated["feeds"][0]["new_hits"], 0)
        self.assertEqual(changed["feeds"][0]["new_hits"], 1)
        entries = self.store.list_feed_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual(len({entry["snapshot_sha256"] for entry in entries}), 2)
        self.assertTrue(all(entry["status"] == "pending" for entry in entries))

    def test_atom_nested_content_is_extracted(self):
        entry = parse_feed(fixture("atom_nested.xml"))[0]
        self.assertIn("Nested public record content.", entry["summary"])
        self.assertIn("Amber archive keyword is present.", entry["summary"])
        self.assertEqual(entry["guid"], "tag:records.example.test,2026:item-two")

    def test_atom_fixture_runs_through_fetch_and_monitor_without_network(self):
        with patch(
            "coldcase.monitor.request_feed_url",
            return_value=(200, None, fixture("atom_nested.xml")),
        ) as request:
            result = FeedMonitor(self.store).run_once()

        request.assert_called_once_with("https://records.example.test/feed.xml")
        self.assertEqual(result["feeds"][0]["status"], "success")
        self.assertEqual(result["feeds"][0]["items_seen"], 1)
        self.assertEqual(result["feeds"][0]["new_hits"], 1)
        entries = self.store.list_feed_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "Nested content notice")
        self.assertIn("Amber archive keyword is present.", entries[0]["summary"])

    def test_utf16_feed_with_internal_entity_declaration_is_rejected(self):
        feed = (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<!DOCTYPE feed [<!ENTITY expansion "expanded text">]>'
            '<rss><channel><item><title>&expansion;</title>'
            '<link>https://records.example.test/item</link>'
            '</item></channel></rss>'
        ).encode("utf-16")
        with self.assertRaisesRegex(ValueError, "declarations are not accepted"):
            parse_feed(feed)

    def test_private_literal_and_mixed_dns_answers_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "public IP"):
            monitor.resolve_public_https("https://127.0.0.1/feed.xml")
        public = (2, 1, 6, "", ("8.8.8.8", 443))
        private = (2, 1, 6, "", ("10.0.0.8", 443))
        with patch(
            "coldcase.monitor.socket.getaddrinfo", return_value=[public, private]
        ):
            with self.assertRaisesRegex(ValueError, "public IP"):
                monitor.resolve_public_https("https://feeds.example.test/feed.xml")

    def test_redirect_to_private_or_non_https_destination_is_blocked(self):
        initial = "https://records.example.test/feed.xml"
        real_request = monitor.request_feed_url

        def redirect_then_request(url):
            if url == initial:
                return 302, "http://127.0.0.1/private", b""
            return real_request(url)

        with patch(
            "coldcase.monitor.request_feed_url", side_effect=redirect_then_request
        ) as request, patch("coldcase.monitor.socket.create_connection") as connect:
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                monitor.fetch_feed(initial)
        self.assertEqual(request.call_count, 2)
        connect.assert_not_called()

    def test_relative_https_redirect_resolves_against_source(self):
        with patch(
            "coldcase.monitor.request_feed_url",
            side_effect=[
                (302, "/feed-v2.xml", b""),
                (200, None, fixture("rss_initial.xml")),
            ],
        ) as request:
            body = monitor.fetch_feed("https://records.example.test/feed.xml")
        self.assertEqual(body, fixture("rss_initial.xml"))
        self.assertEqual(
            request.call_args_list[1].args[0],
            "https://records.example.test/feed-v2.xml",
        )


if __name__ == "__main__":
    unittest.main()
