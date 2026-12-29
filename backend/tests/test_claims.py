"""Finding the figures in a text, and telling the ones the research has from the ones it does not."""

from __future__ import annotations

import time

import pytest

from app.quality.claims import Evidence, claims, figures


def _texts(text: str) -> list[str]:
    return [c.text for c in claims(text)]


def test_percentages_money_multiples_and_large_counts_are_claims():
    text = "Save 40% and $1.5M across 2,500 teams, 3x faster, 10k users"
    assert _texts(text) == ["40%", "$1.5M", "2,500", "3x", "10k"]


@pytest.mark.parametrize(
    "text",
    [
        "3 tips for week 2 of 2026, 100% free, 0% compromise",
        "ISO 27001 and SOC 2 for B2B teams",
        "sub-15m response times, 5 times a week",
        "4K and 8K video",
        "https://example.com/68b9/40%25/2,500",
    ],
)
def test_numbers_that_claim_nothing_are_left_alone(text):
    assert _texts(text) == []


def test_both_ends_of_a_range_share_the_unit():
    assert [(f.kind, f.value) for f in figures("40-50% of cases")] == [("percent", 40), ("percent", 50)]
    assert [(f.kind, f.value) for f in figures("$535-537.5 million")] == [("money", 535e6), ("money", 537.5e6)]
    assert [(f.kind, f.value) for f in figures("from 100K to 4M users")] == [("count", 1e5), ("count", 4e6)]


@pytest.mark.parametrize(
    ("claim", "source"),
    [
        ("$1.2B", "worth $1.2 billion"),
        ("40%", "resolves 40-50% of cases"),
        ("90M users", "90 million users"),
        ("50 percent", "a 50% rise"),
        ("$50M", "raised USD 50 million"),
        ("$1B+", "a $1.25B valuation"),
    ],
)
def test_the_same_figure_written_another_way_is_supported(claim, source):
    assert Evidence({"summary": source}).unsupported(claim) == []


@pytest.mark.parametrize(
    ("claim", "source"),
    [
        ("40%", "40 integrations"),
        ("68%", "![logo](https://cdn.example/68b9b81c-164x40.svg)"),
        ("$1B", "a $1.25B valuation"),
        ("50k+ teams", "used by 9,000 teams"),
        ("10x", "a score of 10/10"),
    ],
)
def test_matching_digits_are_not_enough(claim, source):
    assert len(Evidence({"summary": source}).unsupported(claim)) == 1


def test_our_own_scores_are_not_a_source():
    assert Evidence({"summary": "", "aeo_details": [{"quote": "up 40%"}]}).unsupported("up 40%")


def test_facts_are_the_sentences_that_carry_a_figure():
    research = {"summary": "Acme builds widgets. Acme has 9,000 customers worldwide. It has 9,000 customers."}
    assert Evidence(research).facts() == ["Acme has 9,000 customers worldwide.", "It has 9,000 customers."]


def test_a_huge_page_does_not_stall_the_run():
    """The first version looked back over the whole page at every number, so a long scrape took minutes."""
    page = "Order 12,345 shipped to 9 warehouses on day 17. " * 20_000  # about 1 MB
    started = time.perf_counter()
    assert Evidence({"site_content": page}).unsupported("12,345 orders and 40%")[0].text == "40%"
    assert time.perf_counter() - started < 15
