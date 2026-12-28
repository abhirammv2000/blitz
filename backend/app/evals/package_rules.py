"""Checks a marketing package against the rules its own prompts set, without a model.

The agents' prompts are full of rules that can be counted: three posts per segment, LinkedIn posts of 150 to 200 words,
headlines of at most 30 characters, no invented statistics. Each check returns how many times a rule applied and how
many times it was kept, so a package with more segments is not punished for having more chances to break one.

This measures whether the brief was followed. It says nothing about whether the copy is any good.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

_PLATFORMS = ("Google Ads", "Meta Ads", "LinkedIn Ads")
_HEADLINE_LIMIT = {"Google Ads": 30, "Meta Ads": 40, "LinkedIn Ads": 40}
_HASHTAGS = {"instagram": (5, 8), "twitter": (2, 3), "linkedin": (2, 4)}
_STAGES = ["prospect", "contacted", "engaged", "converted"]
_FORMULA = re.compile(r"^for .+ who .+ is the .+ that ", re.IGNORECASE | re.DOTALL)

# A statistic is a number that claims something: a percentage, money, a multiple, or a count of 1,000 or more.
# Plain small numbers ("3 tips", "15 minutes", "Week 2") are not claims about the company.
_STATISTIC = re.compile(
    r"[$€£]\s?\d[\d,.]*\s?(?:[kmbt]\b|million|billion|trillion)?"
    r"|\d[\d,.]*\s?%"
    r"|\d[\d,.]*\s?(?:[kmb]\b|million|billion)"
    r"|\b\d+(?:\.\d+)?x\b|\b\d{1,3}(?:,\d{3})+\b|\b\d{4,}\b",
    re.IGNORECASE,
)


def words(text: str) -> int:
    return len(text.split())


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _ref(text: str) -> str:
    """An ad reference as bare words. The agents write "Segment + Platform", "Segment - Platform" or no sign at all."""
    return " ".join(re.findall(r"\w+", text.lower()))


def _platform(name: str) -> str:
    name = name.lower()
    return "twitter" if "twitter" in name or name in ("x", "x.com") else name


def _digits(number: str) -> str:
    return re.sub(r"[^\d.]", "", number).strip(".")


def statistics_in(text: str) -> list[str]:
    """Statistics claimed in a text, leaving out years and "100%", which is a figure of speech more often than not."""
    found = (m.group().strip() for m in _STATISTIC.finditer(text))
    return [f for f in found if not re.fullmatch(r"(19|20)\d\d|100\s?%", f)]


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [] if value is None or isinstance(value, bool) else [str(value)]


def outward_copy(package: dict) -> list[str]:
    """The texts a customer would read. Internal notes, such as deal sizes for a persona, are left out."""
    content, sales, ads = package["content"], package["sales"], package["ads"]
    return (
        [p["post_copy"] for p in content["social_posts"]]
        + [f"{e['subject']} {e['preview_text']} {e['body']}" for e in content["email_campaigns"]]
        + [f"{e['subject']} {e['body']}" for s in sales["email_sequences"] for e in s["emails"]]
        + [f"{t['connection_request']} {t['follow_up_1']} {t['follow_up_2']}" for t in sales["linkedin_templates"]]
        + [f"{a['headline']} {a['body']}" for a in ads["ad_copies"] + ads["ab_variations"]]
    )


def unsupported_statistics(package: dict, research: dict) -> tuple[int, int]:
    """(statistics in the copy that are nowhere in the research, all statistics in the copy)."""
    known = {_digits(n) for s in _strings(research) for n in re.findall(r"\d[\d,.]*", s)}
    claimed = [s for text in outward_copy(package) for s in statistics_in(text)]
    return sum(_digits(c) not in known for c in claimed), len(claimed)


def check_package(package: dict, research: dict) -> dict[str, tuple[int, int]]:
    """Rule name to (times kept, times it applied)."""
    kept: dict[str, list[int]] = defaultdict(lambda: [0, 0])

    def rule(name: str, ok: bool) -> None:
        kept[name][0] += bool(ok)
        kept[name][1] += 1

    profile, content, sales, ads = package["profile"], package["content"], package["sales"], package["ads"]
    segments = package["audience"]["segments"]
    names = [s["name"] for s in segments]
    known = {_norm(n) for n in names}

    # profile
    rule("profile: 3-4 values", 3 <= len(profile["brand_dna"]["values"]) <= 4)
    rule("profile: positioning follows the format", bool(_FORMULA.search(profile["positioning_statement"])))
    rule("profile: 2-3 audiences", 2 <= len(profile["target_audiences"]) <= 3)
    rule("profile: 3-5 USPs", 3 <= len(profile["usps"]) <= 5)
    rule("profile: 2-3 competitive edges", 2 <= len(profile["competitive_edges"]) <= 3)
    rule("profile: 3-4 messaging pillars", 3 <= len(profile["messaging_pillars"]) <= 4)
    rule("profile: 3-4 marketing gaps", 3 <= len(profile["marketing_gaps"]) <= 4)

    # audience
    rule("audience: 4-5 segments", 4 <= len(segments) <= 5)
    rule("audience: at least one medium or low fit", any(s["fit_label"].lower() in ("medium", "low") for s in segments))
    copied = {_norm(p) for a in profile["target_audiences"] for p in a["pain_points"]}
    for s in segments:
        rule("audience: pain points not copied from the profile", not copied & {_norm(p) for p in s["pain_points"]})

    # every segment is served, under the name the audience part gave it
    posts = Counter((_norm(p["segment"]), _platform(p["platform"])) for p in content["social_posts"])
    emails = Counter(_norm(e["segment"]) for e in content["email_campaigns"])
    blogs = Counter(_norm(b["audience_segment"]) for b in content["blog_outlines"])
    sequences = {_norm(s["segment"]): s["emails"] for s in sales["email_sequences"]}
    messages = Counter(_norm(t["segment"]) for t in sales["linkedin_templates"])
    copies = Counter((_norm(a["segment"]), a["platform"]) for a in ads["ad_copies"])
    for n in known:
        for platform in _HASHTAGS:
            rule("content: one post per segment and platform", posts[(n, platform)] == 1)
        rule("content: one email per segment", emails[n] == 1)
        rule("content: one blog outline per segment", blogs[n] == 1)
        rule("sales: one sequence of 3 emails per segment", len(sequences.get(n, [])) == 3)
        rule("sales: LinkedIn messages for every segment", messages[n] == 1)
        for platform in _PLATFORMS:
            rule("ads: an ad for every segment and platform", copies[(n, platform)] >= 1)
    used = (
        [p["segment"] for p in content["social_posts"]]
        + [s["segment"] for s in sales["email_sequences"]]
        + [a["segment"] for a in ads["ad_copies"]]
    )
    for name in used:
        rule("all: segment names match the audience part", _norm(name) in known)

    # content
    for p in content["social_posts"]:
        platform = _platform(p["platform"])
        if platform == "linkedin":
            rule("content: LinkedIn posts of 150-200 words", 150 <= words(p["post_copy"]) <= 200)
        if platform == "twitter":
            rule("content: Twitter posts under 280 characters", len(p["post_copy"]) < 280)
        if platform in _HASHTAGS:
            low, high = _HASHTAGS[platform]
            rule("content: number of hashtags", low <= len(p["hashtags"]) <= high)
    for e in content["email_campaigns"]:
        rule("content: preview text at most 90 characters", len(e["preview_text"]) <= 90)
        rule("content: email body at most 200 words", words(e["body"]) <= 200)
    for b in content["blog_outlines"]:
        rule("content: at most 5 blog sections", len(b["sections"]) <= 5)
    weeks = defaultdict(list)
    for c in content["content_calendar"]:
        if m := re.search(r"week\s*(\d)", c["timing"], re.IGNORECASE):
            weeks[int(m.group(1))].append(c)
    for week in range(1, 5):
        entries = weeks.get(week, [])
        rule("content: 3-4 calendar entries a week", 3 <= len(entries) <= 4)
        rule(
            "content: each week mixes segments and channels",
            len({_norm(c["segment"]) for c in entries}) >= 2 and len({c["channel"].lower() for c in entries}) >= 2,
        )

    # sales
    for steps in sequences.values():
        if len(steps) == 3:
            delays = [s["delay_days"] for s in steps]
            rule("sales: days between emails", delays[0] == 0 and 3 <= delays[1] <= 5 and 4 <= delays[2] <= 7)
    for t in sales["linkedin_templates"]:
        rule("sales: connection request at most 300 characters", len(t["connection_request"]) <= 300)
    tiers = [t["tier"].lower() for t in sales["lead_scoring"]]
    rule("sales: hot, warm and cold tiers", tiers == ["hot", "warm", "cold"])
    rule("sales: the 4 stages in order", [s["stage"].lower() for s in sales["pipeline_stages"]] == _STAGES)

    # ads
    refs = set()
    for a in ads["ad_copies"]:
        refs.add(_ref(f"{a['segment']} {a['platform']}"))
        rule("ads: headline length", len(a["headline"]) <= _HEADLINE_LIMIT.get(a["platform"], 40))
        rule("ads: at most 50 words", words(f"{a['headline']} {a['body']} {a['cta']}") <= 50)
        if a["platform"] == "Meta Ads":
            rule("ads: Meta body of 125-250 characters", 125 <= len(a["body"]) <= 250)
        if a["platform"] == "LinkedIn Ads":
            rule("ads: LinkedIn body of 100-200 characters", 100 <= len(a["body"]) <= 200)
    variants = Counter(_ref(v["ad_copy_ref"]) for v in ads["ab_variations"])
    for ref in refs:
        rule("ads: 2-3 variations of every ad", 2 <= variants[ref] <= 3)

    return {name: (k, n) for name, (k, n) in kept.items()}


def score(checks: dict[str, tuple[int, int]]) -> float:
    """The mean over the rules, each counting once however often it applied."""
    return sum(k / n for k, n in checks.values()) / len(checks)
