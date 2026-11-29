import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from coldcase import analysis, monitor
from coldcase.cli import main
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
