"""Compares the five-agent pipeline with one agent that writes the same marketing package in a single call.

    cd backend
    python agent_comparison.py run --source <folder with blitz.db and chroma_data> --max-usd 2
    python agent_comparison.py judge --source <same folder> --max-usd 1
    python agent_comparison.py report --source <same folder>

The five-agent side is not run again. It comes from complete runs that were already logged: their packages from Chroma,
their tokens and times from the telemetry. The single agent gets the research stored for those same runs, so both write
from identical input. Research (agent 0) and image prompts are the same step in both designs and are left out of both.

`run` and `judge` call a paid model. --max-usd is a hard limit on each: no call starts once the tokens used so far,
thinking tokens included, are worth that much. Results are saved as they arrive, so a stopped run goes on where it
left off. A call the service refuses (no credit left, rate limit, outage) stops the run and is not counted against
either design. The generated packages stay on this machine. Only the summary is meant to be committed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from math import comb
from pathlib import Path

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
# an in-memory store, so a comparison can never write into the real one
os.environ["CHROMA_IN_MEMORY"] = "true"
os.environ["CHROMA_DISABLE_EMBEDDINGS"] = "true"
# the logged runs were all made with this model, so the single agent has to use it too
MODEL = os.environ.setdefault("PRIMARY_MODEL", "gemini/gemini-3.6-flash")

from app.agents.single_agent import run_single_agent  # noqa: E402
from app.core import llm  # noqa: E402
from app.db import store_agent_output  # noqa: E402
from app.evals.package_rules import check_package, outward_copy, score, unsupported_statistics, words  # noqa: E402

PARTS = ("profile", "audience", "content", "sales", "ads")
WRITERS = ("agent_1_profile", "agent_2_audience", "agent_3_content", "agent_4_sales", "agent_5_ads", "critic_ads")

# US dollars per million tokens (input, output). Thinking tokens are billed as output.
# Gemini 3.6 Flash is half this price until 2026-12-31
PRICE = (1.50, 7.50)


def usd(input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * PRICE[0] + output_tokens * PRICE[1]) / 1e6


# ---- the logged five-agent runs ----


def load_logged(source: Path) -> dict[str, dict]:
    """The newest complete run of every company, by run id: research, package, tokens and seconds."""
    documents: dict[str, dict] = defaultdict(dict)
    rows: dict[int, dict] = defaultdict(dict)
    with sqlite3.connect(f"file:{(source / 'chroma_data' / 'chroma.sqlite3').as_posix()}?mode=ro", uri=True) as db:
        for row, key, value in db.execute("select id, key, string_value from embedding_metadata"):
            rows[row][key] = value
    for r in rows.values():
        documents[r["run_id"]][r["agent"]] = json.loads(r["chroma:document"])

    calls: dict[str, list] = defaultdict(list)
    with sqlite3.connect(f"file:{(source / 'blitz.db').as_posix()}?mode=ro", uri=True) as db:
        query = (
            "select run_id, agent, prompt_tokens, completion_tokens, latency_ms, model from llm_calls "
            "where status = 'success' and model_group = 'primary' order by id"
        )
        for run_id, agent, tokens_in, tokens_out, ms, model in db.execute(query):
            if agent in WRITERS:
                calls[run_id].append((agent, tokens_in, tokens_out, ms / 1000, model))

    newest = {}
    for run_id, made in calls.items():  # in the order they were logged
        docs = documents.get(run_id, {})
        if not all(p in docs for p in (*PARTS, "research_decision")) or {c[4] for c in made} != {MODEL.split("/")[-1]}:
            continue
        seconds: dict[str, float] = defaultdict(float)
        for agent, _, _, s, _ in made:
            seconds[agent] += s
        first = seconds["agent_1_profile"] + seconds["agent_2_audience"]
        last = (seconds["agent_3_content"], seconds["agent_4_sales"], seconds["agent_5_ads"] + seconds["critic_ads"])
        newest[docs["research_decision"]["company_name"]] = (
            run_id,
            {
                "research": docs["research_decision"],
                "package": {p: docs[p] for p in PARTS},
                "calls": len(made),
                "input_tokens": sum(c[1] for c in made),
                "output_tokens": sum(c[2] for c in made),
                "seconds": first + sum(last),
                # content, sales and ads only read what comes before all three, so they could run at the same time
                "seconds_if_parallel": first + max(last),
            },
        )
    return dict(newest.values())


# ---- spending ----


class Stop(Exception):
    """The run has to end here. Nothing is recorded for the call that caused it."""


def bare_router():
    """The app's model without its retries and its fallback: a retried call would be paid for without being counted,
    and a fallback would answer with a different model."""
    return llm._router or llm.build_router(resilience_disabled=True)


class Meter:
    """Stands in for the shared router: passes calls on, records tokens and time, and refuses to go over the limit."""

    def __init__(self, inner, max_usd: float, already_spent: float = 0.0):
        self.inner, self.max_usd, self.spent = inner, max_usd, already_spent
        self.last: dict = {}

    async def acompletion(self, **kwargs):
        if self.spent >= self.max_usd:
            raise Stop(f"${self.spent:.3f} of the ${self.max_usd} limit used")
        started = time.perf_counter()
        try:
            response = await self.inner.acompletion(**kwargs)
        except Exception as e:
            raise Stop(f"the service refused a call: {type(e).__name__}: {str(e)[:300]}") from e
        usage = response.usage
        tokens_in = usage.prompt_tokens
        # from the total, so thinking tokens are counted whichever field the provider puts them in
        tokens_out = max(usage.total_tokens - tokens_in, usage.completion_tokens)
        self.spent += usd(tokens_in, tokens_out)
        self.last = {
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "seconds": round(time.perf_counter() - started, 2),
            "finish_reason": response.choices[0].finish_reason,
            "model": response.model,
        }
        return response


def read_lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def spent_in(records: list[dict]) -> float:
    return sum(usd(r.get("input_tokens", 0), r.get("output_tokens", 0)) for r in records)


async def run_single(source: Path, out: Path, max_usd: float, limit: int = 0) -> None:
    logged = load_logged(source)
    done = read_lines(out)
    finished = {r["run_id"] for r in done}
    meter = Meter(bare_router(), max_usd, spent_in(done))
    llm._router = meter
    todo = [r for r in logged if r not in finished][: limit or None]
    print(f"{len(logged)} logged companies, {len(finished)} done, {len(todo)} to run, ${meter.spent:.3f} spent so far")
    for run_id in todo:
        research = logged[run_id]["research"]
        store_agent_output(run_id, "research_decision", json.dumps(research))
        meter.last = {}
        record = {"run_id": run_id, "company": research["company_name"], "package": None, "error": None}
        try:
            record["package"] = (await run_single_agent(run_id)).model_dump()
        except Stop as stop:
            print(f"stopped: {stop}")
            return
        except Exception as e:  # noqa: BLE001 - a package that cannot be read is a result, not a reason to stop
            record["error"] = f"{type(e).__name__}: {str(e)[:300]}"
        record.update(meter.last)
        append(out, record)
        print(f"  {record['company']:14} {record.get('seconds')}s {record.get('output_tokens')} tokens out "
              f"{record['error'] or 'ok'} ${meter.spent:.3f}", flush=True)  # fmt: skip


# ---- the blind judge ----

# One short piece at a time. The first version showed two whole packages in one prompt, and the judge picked the one it
# read first in 33 of 34 comparisons, so it said nothing about quality.
JUDGE_PROMPT = """\
You are the marketing director of {company}. Two writers each wrote {what} for you. You do not know who wrote which.

What the company does: {positioning}

## Text A
{a}

## Text B
{b}

Which one would you rather use? Judge how specific it is to {company}, how convincing it is to the reader it is \
written for, and how little editing it needs. Length and the order they are shown in are not reasons to prefer one.

Return ONLY valid JSON: {{"better": "A" or "B" or "tie", "reason": "one sentence"}}
"""
PIECES = {
    "positioning": "a positioning statement",
    "post": "a LinkedIn post",
    "email": "the first email of a sales sequence",
    "ad": "a Google ad",
}


def pieces(package: dict) -> dict[str, str]:
    """The first one of each kind that the package has."""
    post = next(p for p in package["content"]["social_posts"] if p["platform"].lower() == "linkedin")
    email = package["sales"]["email_sequences"][0]["emails"][0]
    ad = next(a for a in package["ads"]["ad_copies"] if a["platform"].lower() == "google ads")
    return {
        "positioning": package["profile"]["positioning_statement"],
        "post": post["post_copy"],
        "email": f"Subject: {email['subject']}\n\n{email['body']}",
        "ad": f"{ad['headline']}\n{ad['body']}\n[{ad['cta']}]",
    }


async def judge(source: Path, singles: Path, out: Path, max_usd: float, limit: int = 0) -> None:
    logged = load_logged(source)
    done = read_lines(out)
    finished = {(r["run_id"], r["piece"], r["single_is"]) for r in done}
    meter = Meter(bare_router(), max_usd, spent_in(done))
    for r in [x for x in read_lines(singles) if x["package"]][: limit or None]:
        run = logged[r["run_id"]]
        single, multi = pieces(r["package"]), pieces(run["package"])
        # judged twice with the sides swapped, because a judge can prefer whichever it reads first
        for piece, single_is in ((p, s) for p in PIECES for s in ("A", "B")):
            if (r["run_id"], piece, single_is) in finished:
                continue
            a, b = (single[piece], multi[piece]) if single_is == "A" else (multi[piece], single[piece])
            prompt = JUDGE_PROMPT.format(
                company=r["company"], what=PIECES[piece], positioning=run["research"].get("summary", ""), a=a, b=b
            )
            try:
                response = await meter.acompletion(
                    model="primary", messages=[{"role": "user", "content": prompt}], temperature=0.0, timeout=120,
                    response_format={"type": "json_object"},
                )  # fmt: skip
                verdict = json.loads(response.choices[0].message.content)
            except Stop as stop:
                print(f"stopped: {stop}")
                return
            except ValueError as e:
                print(f"  {r['company']}: the judge's answer could not be read ({e})")
                verdict = {}  # kept, so its cost is counted, and left out of the result
            who = {"run_id": r["run_id"], "company": r["company"], "piece": piece, "single_is": single_is}
            append(out, {**who, "verdict": verdict, **meter.last})
            picked = winner(verdict, single_is)
            print(f"  {r['company']:14} {piece:12} single is {single_is}: {picked} ${meter.spent:.3f}", flush=True)


def answer(verdict: dict) -> str:
    """ "A", "B" or "tie". The judge sometimes writes "Text A"."""
    last = str(verdict.get("better", "")).strip().upper().split(" ")[-1]
    return last if last in ("A", "B") else "tie"


def winner(verdict: dict, single_is: str) -> str:
    side = answer(verdict)
    return "tie" if side == "tie" else "single" if side == single_is else "multi"


def combine(judgements: list[dict]) -> dict[str, Counter]:
    """One result per company and piece. A side wins only if it won in both orders."""
    pairs = defaultdict(list)
    for j in judgements:
        if j["verdict"]:
            pairs[j["run_id"], j["piece"]].append(winner(j["verdict"], j["single_is"]))
    out = {p: Counter() for p in PIECES}
    for (_, piece), winners in pairs.items():
        if len(winners) == 2:
            out[piece][winners[0] if winners[0] == winners[1] else "tie"] += 1
    return out


# ---- the report ----


def sign_test(wins: int, losses: int) -> float:
    n = wins + losses
    return min(1.0, 2 * sum(comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n) if n else 1.0


def bootstrap(differences: list[float], rounds: int = 5000) -> tuple[float, float]:
    rng = random.Random(0)
    means = sorted(statistics.mean(rng.choices(differences, k=len(differences))) for _ in range(rounds))
    return means[int(0.025 * rounds)], means[int(0.975 * rounds)]


def describe(package: dict, research: dict) -> dict:
    unsupported, claimed = unsupported_statistics(package, research)
    return {
        "rules": score(check_package(package, research)),
        "unsupported_statistics": unsupported,
        "statistics": claimed,
        "segments": len(package["audience"]["segments"]),
        "copy_words": sum(words(t) for t in outward_copy(package)),
        "ab_variations": len(package["ads"]["ab_variations"]),
    }


def _measure(run: dict, package: dict, research: dict) -> dict:
    kept = {k: run[k] for k in ("seconds", "input_tokens", "output_tokens")}
    return {**describe(package, research), **kept, "usd": usd(run["input_tokens"], run["output_tokens"])}


def summarize(logged: dict, singles: list[dict], judgements: list[dict]) -> dict:
    tried = [r for r in singles if r["run_id"] in logged]
    ok = [r for r in tried if r["package"]]
    summary = {"companies": len(tried), "single_failed": len(tried) - len(ok), "multi": {}, "single": {}}
    summary.update(paired={}, rules={}, judge={})
    if not ok:
        return summary

    packages = {"multi": [logged[r["run_id"]]["package"] for r in ok], "single": [r["package"] for r in ok]}
    runs = {"multi": [logged[r["run_id"]] for r in ok], "single": ok}
    research = [logged[r["run_id"]]["research"] for r in ok]
    rows = {}
    for side in ("multi", "single"):
        rows[side] = [_measure(*x) for x in zip(runs[side], packages[side], research, strict=True)]
        for k in rows[side][0]:
            middle = statistics.median if k == "seconds" else statistics.mean
            summary[side][k] = round(middle(row[k] for row in rows[side]), 4)
        totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for package, facts in zip(packages[side], research, strict=True):
            for rule, (k, n) in check_package(package, facts).items():
                totals[rule][0] += k
                totals[rule][1] += n
        for rule, (k, n) in totals.items():
            summary["rules"].setdefault(rule, {})[side] = round(k / n, 3)
    summary["multi"]["seconds_if_parallel"] = round(
        statistics.median(r["seconds_if_parallel"] for r in runs["multi"]), 1
    )

    for k in ("rules", "unsupported_statistics", "copy_words", "seconds", "usd"):
        differences = [s[k] - m[k] for m, s in zip(rows["multi"], rows["single"], strict=True)]
        up, down = sum(d > 1e-9 for d in differences), sum(d < -1e-9 for d in differences)
        summary["paired"][k] = {
            "single_minus_multi": round(statistics.mean(differences), 4),
            "interval": [round(x, 4) for x in bootstrap(differences)],
            "single_higher": up,
            "multi_higher": down,
            "p": round(sign_test(up, down), 5),
        }
    by_piece = combine(judgements)
    for piece, c in {**by_piece, "all": sum(by_piece.values(), Counter())}.items():
        summary["judge"][piece] = {k: c[k] for k in ("multi", "single", "tie")}
        summary["judge"][piece]["p"] = round(sign_test(c["single"], c["multi"]), 4)
    # half of the answers would be A if the order made no difference
    summary["judge_picked_first"] = [sum(answer(j["verdict"]) == "A" for j in judgements), len(judgements)]
    return summary


def report(source: Path, singles: Path, judged: Path, save: Path | None) -> None:
    s = summarize(load_logged(source), read_lines(singles), read_lines(judged))
    if save:
        save.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")
    print(f"{s['companies']} companies, the single agent failed on {s['single_failed']}\n")
    print(f"{'':26}{'multi':>12}{'single':>12}")
    for k, value in s["multi"].items():
        print(f"{k:26}{value:12.4f}{s['single'].get(k, float('nan')):12.4f}")
    print()
    for k, p in s["paired"].items():
        higher = f"higher on {p['single_higher']} vs {p['multi_higher']}"
        print(f"{k:26} single minus multi {p['single_minus_multi']:+.4f} {p['interval']}, {higher}, p={p['p']}")
    print("\nrules kept, where they differ by 5 points or more")
    for rule, v in s["rules"].items():
        if abs(v.get("multi", 0) - v.get("single", 0)) >= 0.05:
            print(f"  {rule:55}{v.get('multi', 0):8.2f}{v.get('single', 0):8.2f}")
    print(f"\nblind judge, picked the text shown first in {s['judge_picked_first']}")
    for piece, c in s["judge"].items():
        print(f"  {piece:12} {c}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "judge", "report"))
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument(
        "--work", type=Path, help="where generated packages are kept (default: <source>/agent_comparison)"
    )
    parser.add_argument("--max-usd", type=float, default=0.5)
    parser.add_argument("--limit", type=int, default=0, help="stop after this many companies")
    parser.add_argument("--save", type=Path, help="write the summary to this file")
    args = parser.parse_args()
    work = args.work or args.source / "agent_comparison"
    singles, judged = work / "single_packages.jsonl", work / "piece_judgements.jsonl"
    if args.command == "run":
        asyncio.run(run_single(args.source, singles, args.max_usd, args.limit))
    elif args.command == "judge":
        asyncio.run(judge(args.source, singles, judged, args.max_usd, args.limit))
    else:
        report(args.source, singles, judged, args.save)


if __name__ == "__main__":
    main()
