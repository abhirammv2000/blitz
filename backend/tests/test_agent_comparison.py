"""The single agent, the rule checks and the comparison runner, all without a model."""

import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

import agent_comparison as ac
from app.agents import single_agent as sa
from app.core import llm
from app.db import get_agent_output, store_agent_output
from app.evals.package_rules import check_package, score, statistics_in, unsupported_statistics

RESEARCH = {
    "company_name": "Acme",
    "summary": "Acme cut costs by 40% for 2,500 teams.",
    "competitors": [{"name": "Rival"}],
    "press_coverage": [{"snippet": "Acme raised $20M in 2024"}],
    "site_content": "Ship faster.",
}


def make_package() -> dict:
    """A package that keeps every rule."""
    names = [f"Segment {c}" for c in "ABCD"]
    platforms = ("Google Ads", "Meta Ads", "LinkedIn Ads")
    body = {"Google Ads": "Short body", "Meta Ads": "m" * 130, "LinkedIn Ads": "l" * 120}
    tags = {"LinkedIn": 3, "Twitter": 2, "Instagram": 6}
    ad = {"headline": "Ship it", "cta": "Try it", "image_prompt": "", "image_url": None}
    return {
        "profile": {
            "brand_dna": {
                "mission": "m",
                "values": ["a", "b", "c"],
                "tone": "t",
                "voice_example": "v",
                "visual_style": "s",
            },
            "positioning_statement": "For teams who ship late, Acme is the tool that cuts costs by 40%.",
            "target_audiences": [{"segment": s, "pain_points": ["old pain"], "decision_drivers": ["d"]} for s in "xy"],
            "usps": ["1", "2", "3"],
            "competitive_edges": [
                {"competitor": c, "advantage": "a", "vulnerability": "v"} for c in ("Rival", "Other")
            ],
            "messaging_pillars": ["1", "2", "3"],
            "marketing_gaps": [{"gap": "g", "evidence": "e", "recommendation": "r"}] * 3,
        },
        "audience": {
            "segments": [
                {
                    "name": n,
                    "demographics": {},
                    "psychographics": {},
                    "pain_points": [f"pain of {n}"],
                    "buying_triggers": ["t"],
                    "active_channels": ["c"],
                    "reasoning": "r",
                    "fit_label": "High" if i else "Low",
                    "synthetic_attributes": {"avg_deal_size": "$99k"},
                }
                for i, n in enumerate(names)
            ]
        },
        "content": {
            "social_posts": [
                {
                    "segment": n,
                    "platform": p,
                    "post_copy": "word " * (160 if p == "LinkedIn" else 10),
                    "hashtags": ["#x"] * k,
                    "cta": "c",
                }
                for n in names
                for p, k in tags.items()
            ],
            "email_campaigns": [
                {"segment": n, "subject": "s", "preview_text": "p", "body": "b", "cta": "c"} for n in names
            ],
            "blog_outlines": [
                {"title": "t", "target_keyword": "k", "sections": ["1"], "audience_segment": n} for n in names
            ],
            "content_calendar": [
                {
                    "timing": f"Week {w} - Monday",
                    "channel": f"c{i}",
                    "content_type": "t",
                    "content_ref": "r",
                    "segment": names[i],
                }
                for w in range(1, 5)
                for i in range(3)
            ],
        },
        "sales": {
            "email_sequences": [
                {
                    "segment": n,
                    "emails": [
                        {"step": i + 1, "subject": "s", "body": "b", "delay_days": d} for i, d in enumerate((0, 4, 5))
                    ],
                }
                for n in names
            ],
            "linkedin_templates": [
                {"segment": n, "connection_request": "hi", "follow_up_1": "1", "follow_up_2": "2"} for n in names
            ],
            "lead_scoring": [
                {"tier": t, "description": "d", "signals": ["s"], "action": "a"} for t in ("Hot", "Warm", "Cold")
            ],
            "pipeline_stages": [
                {"stage": s, "definition": "d", "entry_criteria": "e", "exit_criteria": "x", "actions": ["a"]}
                for s in ("prospect", "contacted", "engaged", "converted")
            ],
        },
        "ads": {
            "ad_copies": [
                {"segment": n, "platform": p, "headline": "Ship it", "body": body[p], "cta": "Try it"}
                for n in names
                for p in platforms
            ],
            "ad_visuals": [],
            "ab_variations": [
                {**ad, "ad_copy_ref": f"{n} - {p}", "variant_label": v, "body": "b", "test_hypothesis": "h"}
                for n in names
                for p in platforms
                for v in "AB"
            ],
        },
    }


# ---- the rules ----


def test_a_package_that_keeps_every_rule_scores_one():
    checks = check_package(make_package(), RESEARCH)
    assert [name for name, (k, n) in checks.items() if k != n] == []
    assert score(checks) == 1.0


def _long_headline(p):
    p["ads"]["ad_copies"][0]["headline"] = "h" * 31


def _short_linkedin(p):
    p["content"]["social_posts"][0]["post_copy"] = "too short"


def _renamed_segment(p):
    p["sales"]["email_sequences"][0]["segment"] = "Somebody else"


def _one_variation(p):
    p["ads"]["ab_variations"].pop()


def _copied_pain(p):
    p["audience"]["segments"][0]["pain_points"] = ["Old  Pain"]


def _empty_week(p):
    p["content"]["content_calendar"] = p["content"]["content_calendar"][3:]


def _stages(p):
    p["sales"]["pipeline_stages"].reverse()


@pytest.mark.parametrize(
    ("spoil", "rule"),
    [
        (_long_headline, "ads: headline length"),
        (_short_linkedin, "content: LinkedIn posts of 150-200 words"),
        (_renamed_segment, "all: segment names match the audience part"),
        (_one_variation, "ads: 2-3 variations of every ad"),
        (_copied_pain, "audience: pain points not copied from the profile"),
        (_empty_week, "content: 3-4 calendar entries a week"),
        (_stages, "sales: the 4 stages in order"),
    ],
)
def test_each_broken_rule_is_noticed(spoil, rule):
    package = make_package()
    spoil(package)
    kept, applied = check_package(package, RESEARCH)[rule]
    assert kept < applied


@pytest.mark.parametrize("sign", [" - ", " + ", " "])
def test_an_ad_reference_is_matched_however_it_is_joined(sign):
    package = make_package()
    for v in package["ads"]["ab_variations"]:
        v["ad_copy_ref"] = v["ad_copy_ref"].replace(" - ", sign)
    assert check_package(package, RESEARCH)["ads: 2-3 variations of every ad"] == (12, 12)


def test_statistics_are_claims_and_not_every_number():
    assert statistics_in("Save 40% and $1.5M across 2,500 teams, 3x faster, 10k users") == [
        "40%",
        "$1.5M",
        "2,500",
        "3x",
        "10k",
    ]
    assert statistics_in("3 tips for week 2 of 2026, 100% free, in 15 minutes") == []


def test_an_invented_statistic_is_told_from_one_in_the_research():
    package = make_package()
    package["ads"]["ad_copies"][0]["body"] = "Cut costs by 40%. Join 2,500 teams. 68% of buyers agree."
    assert unsupported_statistics(package, RESEARCH) == (1, 3)


# ---- the single agent ----


def test_the_single_prompt_holds_every_agents_rules_and_the_research():
    prompt = sa.build_prompt('{"company_name": "Acme"}')
    for sentence in (
        "Every field must reference concrete evidence",
        "Buying triggers must be EVENTS",
        "LINKEDIN POSTS MUST BE 150-200 WORDS",
        "Exactly 3 emails per audience segment",
        "Do NOT fabricate statistics",
    ):
        assert sentence in prompt
    assert '{"company_name": "Acme"}' in prompt
    # the only place that says what to return is the end, and no placeholder or doubled brace is left
    assert prompt.count("Return ONLY") == 1
    for leftover in ("{research_data}", "{profile_data}", "{audience_data}", "{feedback}", "{{", "}}"):
        assert leftover not in prompt


def test_a_changed_agent_prompt_that_no_longer_fits_is_an_error_not_a_quiet_gap(monkeypatch):
    monkeypatch.setitem(sa._PARTS, "sales", ("no rules here", "GROUNDING RULES"))
    with pytest.raises(ValueError, match="sales prompt"):
        sa.build_prompt("{}")


class FakeRouter:
    def __init__(self, content, tokens=(1000, 200, 1500)):
        self.content, self.tokens, self.calls = content, tokens, []

    async def acompletion(self, **kwargs):
        self.calls.append(kwargs)
        tokens_in, tokens_out, total = self.tokens
        content = self.content(kwargs) if callable(self.content) else self.content
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=tokens_in, completion_tokens=tokens_out, total_tokens=total),
            model="fake",
        )


async def test_one_call_stores_the_five_parts_where_the_agents_would(monkeypatch):
    router = FakeRouter(f"```json\n{json.dumps(make_package())}\n```")
    monkeypatch.setattr(sa, "get_router", lambda: router)
    store_agent_output("single-1", "research_decision", json.dumps(RESEARCH))

    package = await sa.run_single_agent("single-1")

    assert len(router.calls) == 1
    assert router.calls[0]["timeout"] > 90  # the shared limit would cut a reply this long off
    assert len(package.ads.ad_copies) == 12
    for part in ac.PARTS:
        assert json.loads(get_agent_output("single-1", part)) == getattr(package, part).model_dump()


async def test_a_cut_off_reply_raises_and_stores_nothing(monkeypatch):
    monkeypatch.setattr(sa, "get_router", lambda: FakeRouter(json.dumps(make_package())[:-200]))
    store_agent_output("single-2", "research_decision", json.dumps(RESEARCH))
    with pytest.raises(json.JSONDecodeError):
        await sa.run_single_agent("single-2")
    assert get_agent_output("single-2", "profile") is None


# ---- the runner ----


@pytest.fixture
def source(tmp_path):
    """A folder like backend/, with three logged runs: two of the same company, and one that never finished."""
    (tmp_path / "chroma_data").mkdir()
    chroma = sqlite3.connect(tmp_path / "chroma_data" / "chroma.sqlite3")
    chroma.execute("create table embedding_metadata (id integer, key text, string_value text)")
    log = sqlite3.connect(tmp_path / "blitz.db")
    log.execute(
        "create table llm_calls (id integer primary key, run_id text, agent text, model_group text, model text, "
        "prompt_tokens integer, completion_tokens integer, latency_ms integer, status text)"
    )
    row = 0
    seconds = dict(zip(ac.WRITERS, (10, 20, 50, 30, 35, 5), strict=True))
    for run_id, company, complete in (
        ("old", "Acme", True),
        ("new", "Acme", True),
        ("b", "Beta", True),
        ("half", "Gone", False),
    ):
        documents = {"research_decision": {**RESEARCH, "company_name": company}, **(make_package() if complete else {})}
        for agent, document in documents.items():
            row += 1
            for key, value in {"run_id": run_id, "agent": agent, "chroma:document": json.dumps(document)}.items():
                chroma.execute("insert into embedding_metadata values (?, ?, ?)", (row, key, value))
        for agent in ("agent_0_research", *ac.WRITERS):
            log.execute(
                "insert into llm_calls (run_id, agent, model_group, model, prompt_tokens, completion_tokens, "
                "latency_ms, status) values (?, ?, 'primary', 'gemini-3.6-flash', 1000, 100, ?, 'success')",
                (run_id, agent, seconds.get(agent, 99) * 1000),
            )
    chroma.commit()
    log.commit()
    chroma.close()
    log.close()
    return tmp_path


def test_logged_runs_are_the_newest_complete_one_per_company(source):
    logged = ac.load_logged(source)
    assert set(logged) == {"new", "b"}
    run = logged["new"]
    assert run["calls"] == 6  # research is not part of the comparison
    assert (run["input_tokens"], run["output_tokens"]) == (6000, 600)
    assert run["seconds"] == 150
    assert run["seconds_if_parallel"] == 10 + 20 + 50


async def test_a_run_stops_at_the_limit_and_later_goes_on_without_paying_twice(source, tmp_path, monkeypatch):
    router = FakeRouter(json.dumps(make_package()))
    out = tmp_path / "work" / "single.jsonl"
    price = ac.usd(1000, 500)  # 300 thinking tokens show only in the total

    monkeypatch.setattr(llm, "_router", router)
    await ac.run_single(source, out, max_usd=price / 2)
    assert len(ac.read_lines(out)) == 1  # the first call may start, the second may not
    assert ac.spent_in(ac.read_lines(out)) == pytest.approx(price)

    monkeypatch.setattr(llm, "_router", router)
    await ac.run_single(source, out, max_usd=price / 2)
    assert len(router.calls) == 1

    monkeypatch.setattr(llm, "_router", router)
    await ac.run_single(source, out, max_usd=1)
    assert [r["company"] for r in ac.read_lines(out)] == ["Acme", "Beta"]
    assert len(router.calls) == 2


async def test_an_unreadable_package_is_recorded_as_a_failure_with_its_cost(source, tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "_router", FakeRouter("{"))
    out = tmp_path / "single.jsonl"
    await ac.run_single(source, out, max_usd=1)
    records = ac.read_lines(out)
    assert all(r["package"] is None and "JSONDecodeError" in r["error"] and r["output_tokens"] == 500 for r in records)
    summary = ac.summarize(ac.load_logged(source), records, [])
    assert summary["companies"] == summary["single_failed"] == 2


async def test_a_judge_that_always_picks_the_first_package_ends_in_ties(source, tmp_path, monkeypatch):
    singles, judged = tmp_path / "single.jsonl", tmp_path / "judged.jsonl"
    monkeypatch.setattr(llm, "_router", FakeRouter(json.dumps(make_package())))
    await ac.run_single(source, singles, max_usd=1)

    monkeypatch.setattr(llm, "_router", FakeRouter(json.dumps({q: "A" for q in ac.QUESTIONS})))
    await ac.judge(source, singles, judged, max_usd=1)

    judgements = ac.read_lines(judged)
    assert len(judgements) == 4
    assert all(c == {"tie": 2} for c in ac.combine(judgements).values())


async def test_the_judge_is_not_told_who_wrote_what(source, tmp_path, monkeypatch):
    singles = tmp_path / "single.jsonl"
    monkeypatch.setattr(llm, "_router", FakeRouter(json.dumps(make_package())))
    await ac.run_single(source, singles, max_usd=1)
    router = FakeRouter(json.dumps({q: "tie" for q in ac.QUESTIONS}))
    monkeypatch.setattr(llm, "_router", router)
    await ac.judge(source, singles, tmp_path / "judged.jsonl", max_usd=1)
    for call in router.calls:
        prompt = call["messages"][0]["content"].lower()
        assert "single" not in prompt and "multi-agent" not in prompt and "pipeline_stages" in prompt


def test_a_side_wins_only_when_it_wins_in_both_orders():
    def judgement(run, single_is, answer):
        return {"run_id": run, "single_is": single_is, "verdict": {q: answer for q in ac.QUESTIONS}}

    result = ac.combine(
        [
            judgement("1", "A", "A"),
            judgement("1", "B", "B"),
            judgement("2", "A", "B"),
            judgement("2", "B", "A"),
            judgement("3", "A", "A"),
            judgement("3", "B", "tie"),
            judgement("4", "A", "A"),  # its other half is missing, so it is not counted
        ]
    )["overall"]
    assert result == {"single": 1, "multi": 1, "tie": 1}


def test_the_summary_compares_like_with_like(source):
    logged = ac.load_logged(source)
    worse = copy.deepcopy(make_package())
    _long_headline(worse)
    singles = [
        {
            "run_id": r,
            "company": r,
            "package": worse,
            "error": None,
            "seconds": 60.0,
            "input_tokens": 1000,
            "output_tokens": 500,
        }
        for r in logged
    ]
    s = ac.summarize(logged, singles, [])
    assert s["multi"]["rules"] == 1.0 and s["single"]["rules"] < 1.0
    assert s["paired"]["seconds"]["single_minus_multi"] == -90
    assert s["paired"]["seconds"]["multi_higher"] == 2
    assert s["rules"]["ads: headline length"] == {"multi": 1.0, "single": pytest.approx(11 / 12, abs=1e-3)}
    json.dumps(s)


async def test_a_refused_call_stops_the_run_and_is_not_a_failure_of_the_agent(source, tmp_path, monkeypatch):
    class Refuses:
        calls = 0

        async def acompletion(self, **kwargs):
            self.calls += 1
            raise RuntimeError("402 prepayment credits are depleted")

    router = Refuses()
    monkeypatch.setattr(llm, "_router", router)
    await ac.run_single(source, tmp_path / "single.jsonl", max_usd=1)
    assert router.calls == 1
    assert ac.read_lines(tmp_path / "single.jsonl") == []


def test_the_comparison_never_retries_or_falls_back(monkeypatch):
    monkeypatch.setattr(llm, "_router", None)
    router = ac.bare_router()
    assert router.num_retries == 0
    assert not router.fallbacks


def test_an_unreadable_judgement_does_not_count_as_a_tie():
    unread = [{"run_id": "1", "single_is": s, "verdict": {}} for s in "AB"]
    assert ac.combine(unread)["overall"] == {}
