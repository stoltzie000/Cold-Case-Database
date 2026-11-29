"""Deterministic, source-grounded candidate-link suggestions."""

from __future__ import annotations

import itertools
import re

ALGORITHM_VERSION = "lexical-overlap-v1"
STOP_WORDS = {
    "about", "after", "again", "against", "also", "among", "because",
    "before", "being", "between", "could", "does", "during", "each",
    "from", "have", "into", "more", "most", "other", "over", "same",
    "some", "such", "than", "that", "their", "there", "these", "they",
    "the", "this", "those", "through", "under", "very", "were", "what", "when",
    "where", "which", "while", "with", "would",
}
TOKEN_PATTERN = re.compile(r"[\w]{3,}", re.UNICODE)


def terms(text: str) -> set[str]:
    return {
        token for token in TOKEN_PATTERN.findall(text.casefold())
        if token not in STOP_WORDS
    }


def suggest_links(
    corpus: list[dict],
    min_shared_terms: int = 3,
    limit: int = 100,
) -> list[dict]:
    """Suggest cross-case claim pairs; never treats overlap as corroboration."""
    if min_shared_terms < 1:
        raise ValueError("min_shared_terms must be at least 1")
    if not 1 <= limit <= 500:
        raise ValueError("limit must be from 1 to 500")
    if len(corpus) > 2000:
        raise ValueError("analysis is limited to 2,000 reviewed claims per run")

    prepared = [
        (
            claim,
            terms(claim["statement"]),
            {source["source_id"] for source in claim["sources"]},
        )
        for claim in corpus
        if claim["status"] in {"accepted", "contested"} and claim["sources"]
    ]
    suggestions = []
    for (left, left_terms, left_sources), (right, right_terms, right_sources) in (
        itertools.combinations(prepared, 2)
    ):
        if left["case_id"] == right["case_id"]:
            continue
        common_sources = left_sources & right_sources
        common_terms = sorted(left_terms & right_terms)
        if not common_sources and len(common_terms) < min_shared_terms:
            continue

        left_source_map = {
            source["source_id"]: source for source in left["sources"]
        }
        shared_sources = [
            {
                "source_id": source_id,
                "title": left_source_map[source_id]["title"],
                "url": left_source_map[source_id]["url"],
            }
            for source_id in sorted(common_sources)
        ]
        kind = (
            "shared_source_and_text_overlap" if shared_sources and common_terms
            else "shared_source" if shared_sources
            else "text_overlap"
        )
        suggestions.append({
            "kind": kind,
            "claim_a": left,
            "claim_b": right,
            "basis": {
                "shared_sources": shared_sources,
                "shared_terms": common_terms,
            },
            "limitations": [
                "Shared terms or citations do not establish that claims describe the same event or person.",
                "A shared publication is not independent corroboration.",
                "Reviewers should inspect passages, dates, contradictions, and alternative explanations.",
            ],
        })

    suggestions.sort(
        key=lambda item: (
            item["kind"] == "text_overlap",
            -len(item["basis"]["shared_sources"]),
            -len(item["basis"]["shared_terms"]),
            item["claim_a"]["claim_id"],
            item["claim_b"]["claim_id"],
        )
    )
    return suggestions[:limit]
