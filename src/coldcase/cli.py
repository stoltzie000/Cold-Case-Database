"""Local command-line interface for Cold Case records and review."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from coldcase.analysis import ALGORITHM_VERSION, suggest_links
from coldcase.export import read_case_dossier, write_dossier
from coldcase.import_case import import_dossier
from coldcase.maintenance import audit_database, backup_database
from coldcase.monitor import FeedMonitor
from coldcase.store import Store


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="coldcase",
        description="Local-first, source-grounded Cold Case research tools.",
    )
    commands = root.add_subparsers(dest="command", required=True)

    def database_arg(command: argparse.ArgumentParser) -> None:
        command.add_argument("--db", help="local SQLite path (default is outside this repository)")

    initialize = commands.add_parser("init", help="initialize the local Cold Case database")
    database_arg(initialize)

    backup = commands.add_parser(
        "backup", help="create and verify a consistent SQLite backup"
    )
    database_arg(backup)
    backup.add_argument("--output", required=True)
    backup.add_argument(
        "--force", action="store_true", help="replace an existing backup file"
    )

    audit = commands.add_parser(
        "audit", help="read-only integrity and provenance audit"
    )
    database_arg(audit)

    case = commands.add_parser("add-case", help="create a case record")
    database_arg(case)
    case.add_argument("--title", required=True)
    case.add_argument("--description", default="")
    case.add_argument("--jurisdiction", default="")
    case.add_argument("--event-date")

    source = commands.add_parser("add-source", help="register a source")
    database_arg(source)
    source.add_argument("--title", required=True)
    source.add_argument("--url", required=True)
    source.add_argument("--publisher", default="")
    source.add_argument("--publication-date")
    source.add_argument("--event-date")
    source.add_argument("--access-date")
    source.add_argument("--archive-url", default="")
    source.add_argument("--sha256", default="")
    source.add_argument("--notes", default="")

    claim = commands.add_parser("add-claim", help="record an unreviewed claim")
    database_arg(claim)
    claim.add_argument("--case-id", required=True)
    claim.add_argument("--statement", required=True)
    claim.add_argument("--claim-type", required=True)

    link = commands.add_parser("link-source", help="cite a source for a claim")
    database_arg(link)
    link.add_argument("--claim-id", required=True)
    link.add_argument("--source-id", required=True)
    link.add_argument("--relation", required=True)
    link.add_argument("--passage", default="")

    show = commands.add_parser("show-case", help="show a case and its provenance")
    database_arg(show)
    show.add_argument("--case-id", required=True)

    export = commands.add_parser(
        "export-case", help="write a deterministic, read-only JSON case dossier"
    )
    database_arg(export)
    export.add_argument("--case-id", required=True)
    export.add_argument("--output", required=True)
    export.add_argument(
        "--force", action="store_true", help="replace an existing output file"
    )

    import_command = commands.add_parser(
        "import-case", help="preview or transactionally import a case dossier"
    )
    database_arg(import_command)
    import_command.add_argument("--input", required=True)
    import_command.add_argument(
        "--apply", action="store_true", help="apply the import (default is preview only)"
    )

    review_claim = commands.add_parser("review-claim", help="review a source-linked claim")
    database_arg(review_claim)
    review_claim.add_argument("--claim-id", required=True)
    review_claim.add_argument(
        "--status", choices=("accepted", "contested", "rejected", "withdrawn"),
        required=True,
    )
    review_claim.add_argument("--rationale", required=True)

    suggest = commands.add_parser("suggest-links", help="persist candidate claim links")
    database_arg(suggest)
    suggest.add_argument("--min-shared-terms", type=int, default=3)
    suggest.add_argument("--limit", type=int, default=100)

    candidates = commands.add_parser("candidate-links", help="list candidate links")
    database_arg(candidates)
    candidates.add_argument("--status", choices=("pending", "accepted", "rejected"))
    candidates.add_argument("--limit", type=int, default=100)

    review_link = commands.add_parser("review-link", help="review a candidate link")
    database_arg(review_link)
    review_link.add_argument("--candidate-id", required=True)
    review_link.add_argument("--status", choices=("accepted", "rejected"), required=True)
    review_link.add_argument("--rationale", required=True)

    feed = commands.add_parser("add-feed", help="configure an HTTPS RSS/Atom feed")
    database_arg(feed)
    feed.add_argument("--name", required=True)
    feed.add_argument("--url", required=True)
    feed.add_argument("--keywords", nargs="+", required=True)

    feeds = commands.add_parser("feeds", help="list configured feeds")
    database_arg(feeds)

    monitor = commands.add_parser("monitor", help="check configured feeds")
    database_arg(monitor)
    monitor.add_argument("--loop", action="store_true")
    monitor.add_argument("--interval-hours", type=float)

    schedule_monitor = commands.add_parser(
        "schedule-monitor", help="save the local feed-monitor interval"
    )
    database_arg(schedule_monitor)
    schedule_monitor.add_argument("--interval-hours", type=float, required=True)

    hits = commands.add_parser("hits", help="list reviewable feed entries")
    database_arg(hits)
    hits.add_argument("--status", choices=("pending", "reviewed", "dismissed"))
    hits.add_argument("--limit", type=int, default=50)

    review_hit = commands.add_parser("review-hit", help="review or dismiss a feed entry")
    database_arg(review_hit)
    review_hit.add_argument("--hit-id", required=True)
    review_hit.add_argument("--status", choices=("reviewed", "dismissed"), required=True)
    review_hit.add_argument("--rationale", required=True)
    return root


def main(argv: list[str] | None = None) -> None:
    args = parser().parse_args(argv)
    store = Store(Path(args.db) if args.db else None)
    try:
        if args.command == "init":
            store.initialize()
            result = {"database": str(store.path), "initialized": True}
        elif args.command == "backup":
            result = backup_database(store.path, args.output, args.force)
        elif args.command == "audit":
            result = audit_database(store.path)
            print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
            if result["status"] != "pass":
                raise SystemExit(1)
            return
        elif args.command == "add-case":
            result = {"case_id": store.add_case(
                args.title, args.description, args.jurisdiction, args.event_date
            )}
        elif args.command == "add-source":
            result = {"source_id": store.add_source(
                args.title, args.url, args.publisher, args.publication_date,
                args.event_date, args.access_date, args.archive_url, args.sha256,
                args.notes,
            )}
        elif args.command == "add-claim":
            result = {"claim_id": store.add_claim(
                args.case_id, args.statement, args.claim_type
            )}
        elif args.command == "link-source":
            store.link_source(args.claim_id, args.source_id, args.relation, args.passage)
            result = {"linked": True, "claim_id": args.claim_id, "source_id": args.source_id}
        elif args.command == "show-case":
            result = store.show_case(args.case_id)
        elif args.command == "export-case":
            output_path = Path(args.output)
            if output_path.resolve() == store.path.resolve():
                raise ValueError("output path must be different from the database path")
            dossier = read_case_dossier(store.path, args.case_id)
            write_dossier(output_path, dossier, args.force)
            result = {"exported": args.case_id, "output": str(output_path)}
        elif args.command == "import-case":
            result = import_dossier(store.path, args.input, args.apply)
            print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))
            if args.apply and result["status"] == "conflict":
                raise SystemExit(2)
            return
        elif args.command == "review-claim":
            store.review_claim(args.claim_id, args.status, args.rationale)
            result = {"reviewed": args.claim_id, "status": args.status}
        elif args.command == "suggest-links":
            result = store.save_candidate_links(
                suggest_links(
                    store.inference_corpus(), args.min_shared_terms, args.limit
                ),
                ALGORITHM_VERSION,
            )
        elif args.command == "candidate-links":
            result = store.list_candidate_links(args.limit, args.status)
        elif args.command == "review-link":
            store.review_candidate_link(
                args.candidate_id, args.status, args.rationale
            )
            result = {"reviewed": args.candidate_id, "status": args.status}
        elif args.command == "add-feed":
            result = {"feed_id": store.add_feed(args.name, args.url, args.keywords)}
        elif args.command == "feeds":
            result = store.list_feeds()
        elif args.command == "schedule-monitor":
            store.set_monitor_interval(args.interval_hours)
            result = {"interval_hours": args.interval_hours, "saved": True}
        elif args.command == "monitor":
            watcher = FeedMonitor(store)
            if args.loop:
                interval_hours = (
                    args.interval_hours
                    if args.interval_hours is not None
                    else store.get_monitor_interval()
                )
                for result in watcher.run_forever(interval_hours):
                    print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
                return
            result = watcher.run_once()
        elif args.command == "hits":
            result = store.list_feed_entries(args.limit, args.status)
        else:
            store.review_feed_entry(args.hit_id, args.status, args.rationale)
            result = {"reviewed": args.hit_id, "status": args.status}
        print(json.dumps(result, indent=2, ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error) as error:
        print(json.dumps({"error": str(error)}), file=sys.stderr)
        raise SystemExit(2) from error
