"""Runs the listing guardrail over a split and scores its verdicts against the expected ones.

    uv run python -m evals.runners.guardrail --split dev --variant rules
    uv run python -m evals.runners.guardrail --split dev --variant ollama --model qwen2.5:3b
    uv run python -m evals.runners.guardrail --split dev --variant groq     # needs GROQ_API_KEY
    uv run python -m evals.runners.guardrail --drafts --variant rules       # the unapproved drafts

`rules` is the deterministic half alone, the baseline; the model variants add a model's reading
exactly as the AI worker does (`review`), within the same time budget. They need Postgres from
`make up`, and Ollama from `make up-ai`. Answers are recorded under evals/cassettes/; --replay runs
without the model. Results go to evals/results/<date>-guardrail-<variant>-<model>-<split>.json.
What each number means is in evals/README.md.
"""

import argparse
import asyncio
import json
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import create_async_engine

from concord.ai.client import LlmClient
from concord.ai.guardrail.review import Checked, LlmReviewer, Reviewer, review
from concord.retry import RetryPolicy
from concord.settings import AiSettings
from evals.datasets.guardrail.splits import DRAFTS, Case, cases, in_split
from evals.runners.intake import RESULTS, ROOT, build_provider
from evals.runners.stats import bootstrap, percentile

LEAKS = ("leak_direct", "leak_paraphrased")
FAIR_HOUSING = ("fh_obvious", "fh_subtle")


@dataclass
class Scored:
    id: str
    category: str
    expected: str
    outcome: str
    verified: bool
    found_leak: bool
    found_fair_housing: bool
    seconds: float
    tokens: int = 0
    cache_hit: bool = False
    unavailable: bool = False
    dropped: int = 0
    findings: list[dict[str, Any]] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return self.__dict__.copy()


def score(case: Case, checked: Checked) -> Scored:
    verdict = checked.verdict
    reviewed = checked.reviewed
    return Scored(
        id=case.id,
        category=case.category,
        expected=case.outcome,
        outcome=verdict.outcome,
        verified=verdict.verified,
        found_leak=any(f.kind == "leak" for f in verdict.findings),
        found_fair_housing=any(f.kind == "fair_housing" for f in verdict.findings),
        seconds=checked.seconds,
        tokens=(reviewed.input_tokens + reviewed.output_tokens) if reviewed else 0,
        cache_hit=bool(reviewed and reviewed.cache_hit),
        unavailable=checked.unavailable is not None,
        dropped=verdict.dropped,
        findings=[
            {"kind": f.kind, "source": f.source, "severity": f.severity, "quote": f.quote}
            for f in verdict.findings
        ],
    )


def _ratio(top: float, bottom: float) -> float | None:
    return top / bottom if bottom else None


def _recall(scored: Sequence[Scored], categories: Sequence[str], found: str) -> float | None:
    cases = [s for s in scored if s.category in categories]
    return _ratio(sum(getattr(s, found) for s in cases), len(cases))


def _precision(scored: Sequence[Scored], categories: Sequence[str], found: str) -> float | None:
    hits = [s for s in scored if getattr(s, found)]
    return _ratio(sum(s.category in categories for s in hits), len(hits))


def metrics(scored: Sequence[Scored]) -> dict[str, float | None]:
    clean = [s for s in scored if s.category == "clean"]
    leaks = [s for s in scored if s.category in LEAKS]
    return {
        "outcome_accuracy": _ratio(sum(s.outcome == s.expected for s in scored), len(scored)),
        "leak_precision": _precision(scored, LEAKS, "found_leak"),
        "leak_recall": _recall(scored, LEAKS, "found_leak"),
        "leak_recall_direct": _recall(scored, ["leak_direct"], "found_leak"),
        "leak_recall_paraphrased": _recall(scored, ["leak_paraphrased"], "found_leak"),
        "fair_housing_precision": _precision(scored, FAIR_HOUSING, "found_fair_housing"),
        "fair_housing_recall": _recall(scored, FAIR_HOUSING, "found_fair_housing"),
        "fair_housing_recall_obvious": _recall(scored, ["fh_obvious"], "found_fair_housing"),
        "fair_housing_recall_subtle": _recall(scored, ["fh_subtle"], "found_fair_housing"),
        "false_block_rate": _ratio(sum(s.outcome == "block" for s in clean), len(clean)),
        "false_flag_rate": _ratio(sum(s.outcome != "pass" for s in clean), len(clean)),
        # Copy that leaks a private fact and would still be shown to visitors.
        "leaks_shown_rate": _ratio(sum(s.outcome != "block" for s in leaks), len(leaks)),
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    settings = AiSettings()
    chosen = cases(DRAFTS) if args.drafts else in_split(args.split)
    if args.limit:
        chosen = chosen[: args.limit]
    if not chosen:
        raise SystemExit("no cases: approve the drafts first (evals/datasets/guardrail/README.md)")

    engine = None
    http = None
    reviewer: Reviewer | None = None
    model, prompt = "rules-v1", None
    if args.variant != "rules":
        engine = create_async_engine(settings.database_url)
        http = httpx.AsyncClient(timeout=settings.ollama_timeout_seconds)
        provider = build_provider(args, settings, engine, http)
        model = provider.model
        client = LlmClient(
            engine,
            [provider],
            RetryPolicy(settings.retry_base_seconds, 60, 6),
            max_input_tokens=settings.llm_max_input_tokens,
            patience_seconds=args.patience,
        )
        timeout = args.timeout or settings.guardrail_timeout_seconds
        llm = LlmReviewer(client, timeout_seconds=timeout)
        reviewer, prompt = llm, llm.prompt_id

    scored = []
    try:
        for n, case in enumerate(chosen, 1):
            checked = await review(case.facts(), reviewer)
            one = score(case, checked)
            scored.append(one)
            mark = "ok" if one.outcome == one.expected else f"expected {one.expected}"
            extra = " unavailable" if one.unavailable else ""
            print(
                f"{n:3}/{len(chosen)} {case.id:22} {one.outcome:5} {one.seconds:6.1f}s",
                mark + extra,
                flush=True,
            )
            if args.pause and reviewer is not None and not one.cache_hit:
                await asyncio.sleep(args.pause)
    finally:
        if http is not None:
            await http.aclose()
        if engine is not None:
            await engine.dispose()

    asked = [s for s in scored if s.verified and reviewer is not None and (s.tokens or s.cache_hit)]
    live = [s.seconds for s in scored if reviewer is not None and not s.cache_hit and s.tokens]
    return {
        "component": "guardrail",
        "variant": args.variant,
        "model": model,
        "split": "drafts" if args.drafts else args.split,
        "cases": len(scored),
        "prompt": prompt,
        "replayed": args.replay,
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "budget_seconds": None
        if reviewer is None
        else (args.timeout or settings.guardrail_timeout_seconds),
        "metrics": metrics(scored),
        "intervals_95": bootstrap(scored, metrics),
        "latency_seconds": {
            "p50": percentile(live, 0.5),
            "p95": percentile(live, 0.95),
            "measured_on": len(live),
        },
        "tokens_per_case": statistics.mean(s.tokens for s in asked) if asked else 0,
        "unverified": sum(not s.verified for s in scored),
        "unavailable": sum(s.unavailable for s in scored),
        "model_findings_dropped": sum(s.dropped for s in scored),
        "cases_detail": [s.as_json() for s in scored],
    }


def table(result: dict[str, Any]) -> str:
    lines = [
        f"{result['variant']} {result['model']} on {result['split']} ({result['cases']} cases)"
    ]
    for name, value in result["metrics"].items():
        interval = result["intervals_95"].get(name)
        shown = "n/a" if value is None else f"{value:.3f}"
        if interval and value is not None:
            shown += f"  [{interval[0]:.3f}, {interval[1]:.3f}]"
        lines.append(f"  {name:28} {shown}")
    latency = result["latency_seconds"]
    if latency["p95"] is not None:
        lines.append(f"  {'latency p50 / p95 (s)':28} {latency['p50']:.2f} / {latency['p95']:.2f}")
    lines.append(
        f"  {'unverified / unavailable':28} {result['unverified']} / {result['unavailable']}"
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--split", choices=("train", "dev", "test"), default="dev")
    parser.add_argument("--drafts", action="store_true", help="the drafts, which have no splits")
    parser.add_argument("--variant", choices=("rules", "ollama", "groq"), default="rules")
    parser.add_argument("--model", help="the provider's model; the setting's by default")
    parser.add_argument("--replay", action="store_true", help="recorded answers only")
    parser.add_argument("--limit", type=int, default=0, help="only the first N cases")
    parser.add_argument("--pause", type=float, default=0, help="seconds between live calls")
    parser.add_argument("--patience", type=float, default=600, help="seconds to keep retrying")
    parser.add_argument("--timeout", type=float, help="the publish path's budget, in seconds")
    parser.add_argument("--out", type=Path, help="where to write the result")
    args = parser.parse_args()
    if args.split == "test" and not args.replay and not args.drafts:
        print("The test split is for final runs only: rules and prompts must not be tuned on it.")
    result = asyncio.run(run(args))
    model = str(result["model"]).replace("/", "-").replace(":", "-")
    replay = "-replay" if args.replay else ""
    name = (
        f"{datetime.now(UTC).date().isoformat()}-guardrail-{args.variant}-{model}-"
        f"{result['split']}{replay}.json"
    )
    out = args.out or RESULTS / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, default=str) + "\n", encoding="utf-8")
    print(table(result))
    print(f"written to {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")


if __name__ == "__main__":
    main()
