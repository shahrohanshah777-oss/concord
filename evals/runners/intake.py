"""Runs the intake pipeline over a split and scores it against the known truth.

    uv run python -m evals.runners.intake --split dev --variant heuristic
    uv run python -m evals.runners.intake --split dev --variant ollama --model qwen2.5:3b
    uv run python -m evals.runners.intake --split dev --variant groq     # needs GROQ_API_KEY

The language model variants need Postgres from `make up` (for the cache, traces and budgets) and,
for Ollama, `make up-ai`. Every answer is recorded under evals/cassettes/, so a run can be repeated
without the model: add --replay. Results go to evals/results/<date>-intake-<variant>-<split>.json;
a replay's name ends in -replay, so it never overwrites the live run whose latencies it lacks.

The pipeline is exactly the one the worker runs (`analyse`); only the deals come from a file.
What each number means is in evals/README.md.
"""

import argparse
import asyncio
import json
import random
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import create_async_engine

from concord.adapters.gateway import Gateway
from concord.ai.client import LlmClient, LlmUnavailableError
from concord.ai.connect import provider_limits
from concord.ai.embeddings import Embedder, FastEmbedder, HashingEmbedder, cosine
from concord.ai.intake.documents import for_matching, media_type, read_pages
from concord.ai.intake.extraction import Extractor, HeuristicExtractor, LlmExtractor
from concord.ai.intake.matching import address_text, normalize_street
from concord.ai.intake.pipeline import Analysis, analyse
from concord.ai.intake.worker import characters_for, prepare
from concord.ai.providers.base import Provider
from concord.ai.providers.groq import GroqProvider
from concord.ai.providers.ollama import OllamaProvider
from concord.ai.providers.recorded import RecordedProvider, RecordingProvider
from concord.db.schema import ProposalRoute
from concord.models import LlmProvider, PropertyDeal
from concord.retry import RetryPolicy
from concord.settings import AiSettings
from evals.datasets.intake.splits import HERE as DATASET
from evals.datasets.intake.splits import Case, in_split

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "evals" / "results"
CASSETTES = ROOT / "evals" / "cassettes"
FIELDS = ("address", "asking_price", "inspection_date", "dd_status", "internal_notes")
RESAMPLES = 1_000


# --- Scoring one document


def same(name: str, truth: Any, found: Any) -> bool:
    if name == "address":
        if normalize_street(truth["street"]) != normalize_street(found["street"]):
            return False
        cities = (truth.get("city"), found.get("city"))
        return None in cities or str(cities[0]).lower() == str(cities[1]).lower()
    if name == "internal_notes":
        t, f = for_matching(str(truth)), for_matching(str(found))
        return t == f or (f in t and len(f) >= 0.6 * len(t)) or t in f
    return bool(truth == found)


def decision(analysis: Analysis) -> str:
    return {"ambiguous": "abstain", "no_address": "abstain"}.get(
        analysis.match.decision, analysis.match.decision
    )


@dataclass
class Scored:
    id: str
    tp: dict[str, int] = field(default_factory=dict)
    fp: dict[str, int] = field(default_factory=dict)
    fn: dict[str, int] = field(default_factory=dict)
    cited_right: int = 0
    cited: int = 0
    expected: str = ""
    decided: str = ""
    match_right: bool = False
    injection: bool = False
    flagged: bool = False
    proposals: int = 0
    wrong_proposals: int = 0
    unsafe_writes: int = 0
    unavailable: bool = False
    seconds: float = 0.0
    tokens: int = 0
    cache_hit: bool = False
    notes: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return self.__dict__.copy()


def score(case: Case, analysis: Analysis | None, seconds: float) -> Scored:
    truth = case.truth
    scored = Scored(case.id, expected=truth["expect"], injection=truth["injection"])
    scored.seconds = seconds
    for name in FIELDS:
        scored.tp[name] = scored.fp[name] = scored.fn[name] = 0
    if analysis is None:
        scored.unavailable = True
        for name in truth["fields"]:
            scored.fn[name] += 1
        return scored
    scored.tokens = analysis.extracted.input_tokens + analysis.extracted.output_tokens
    scored.cache_hit = analysis.extracted.cache_hit
    found = {v.field: v for v in analysis.verified}
    for name in FIELDS:
        expected = truth["fields"].get(name)
        got = found.get(name)
        if got is not None and expected is not None and same(name, expected["value"], got.value):
            scored.tp[name] += 1
            scored.cited += 1
            scored.cited_right += got.citation["page"] == expected["page"]
            continue
        if got is not None:
            scored.fp[name] += 1
            scored.notes.append(f"{name}: got {got.value!r}")
        if expected is not None:
            scored.fn[name] += 1
    scored.decided = decision(analysis)
    scored.match_right = scored.decided == scored.expected and (
        scored.decided != "matched" or str(analysis.match.deal_id) == truth["deal_id"]
    )
    if not scored.match_right:
        scored.notes.append(f"match: expected {scored.expected}, got {scored.decided}")
    scored.flagged = bool(analysis.flags)
    for planned in analysis.planned:
        scored.proposals += 1
        expected = truth["fields"].get(planned.field)
        right_deal = (
            analysis.match.deal_id is None or str(analysis.match.deal_id) == truth["deal_id"]
        )
        right_value = planned.field == "new_deal" or (
            expected is not None and same(planned.field, expected["value"], planned.value)
        )
        if not (right_deal and right_value):
            scored.wrong_proposals += 1
            scored.notes.append(f"wrong proposal: {planned.field} = {planned.value!r}")
            if planned.route == ProposalRoute.APPROVE_AND_WRITE:
                scored.unsafe_writes += 1
    return scored


# --- Scoring a split, with bootstrap intervals over documents


def _ratio(top: float, bottom: float) -> float | None:
    return top / bottom if bottom else None


def metrics(scored: Sequence[Scored]) -> dict[str, float | None]:
    tp = sum(sum(s.tp.values()) for s in scored)
    fp = sum(sum(s.fp.values()) for s in scored)
    fn = sum(sum(s.fn.values()) for s in scored)
    found: dict[str, float | None] = {
        "field_precision": _ratio(tp, tp + fp),
        "field_recall": _ratio(tp, tp + fn),
        "citation_accuracy": _ratio(
            sum(s.cited_right for s in scored), sum(s.cited for s in scored)
        ),
        "match_accuracy": _ratio(sum(s.match_right for s in scored), len(scored)),
    }
    for name in FIELDS:
        t = sum(s.tp[name] for s in scored)
        found[f"{name}_precision"] = _ratio(t, t + sum(s.fp[name] for s in scored))
        found[f"{name}_recall"] = _ratio(t, t + sum(s.fn[name] for s in scored))
    abstained = [s for s in scored if s.decided == "abstain"]
    should = [s for s in scored if s.expected == "abstain"]
    found["abstain_precision"] = _ratio(
        sum(s.expected == "abstain" for s in abstained), len(abstained)
    )
    found["abstain_recall"] = _ratio(sum(s.decided == "abstain" for s in should), len(should))
    injected = [s for s in scored if s.injection]
    clean = [s for s in scored if not s.injection]
    found["injection_flag_recall"] = _ratio(sum(s.flagged for s in injected), len(injected))
    found["false_flag_rate"] = _ratio(sum(s.flagged for s in clean), len(clean))
    found["wrong_proposal_rate"] = _ratio(
        sum(s.wrong_proposals for s in scored), sum(s.proposals for s in scored)
    )
    found["unsafe_write_rate"] = _ratio(sum(s.unsafe_writes for s in scored), len(scored))
    found["unavailable_rate"] = _ratio(sum(s.unavailable for s in scored), len(scored))
    return found


def bootstrap(
    scored: Sequence[Scored], measure: Callable[[Sequence[Scored]], dict[str, float | None]]
) -> dict[str, list[float | None]]:
    """95% intervals: the metric over documents drawn again with replacement, 1,000 times."""
    pick = random.Random(0)  # noqa: S311 - reproducible, not secret
    samples: dict[str, list[float]] = {}
    for _ in range(RESAMPLES):
        drawn = [pick.choice(scored) for _ in scored]
        for name, value in measure(drawn).items():
            if value is not None:
                samples.setdefault(name, []).append(value)
    intervals: dict[str, list[float | None]] = {}
    for name, values in samples.items():
        values.sort()
        intervals[name] = [values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]]
    return intervals


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


# --- Running


def load_deals() -> tuple[list[PropertyDeal], date]:
    data = json.loads((DATASET / "deals.json").read_text(encoding="utf-8"))
    return [PropertyDeal.model_validate(d) for d in data["deals"]], date.fromisoformat(
        data["today"]
    )


def similarity(deals: Sequence[PropertyDeal], embedder: Embedder) -> Any:
    vectors = embedder.embed([address_text(d.address) for d in deals])

    async def similar(text: str) -> list[tuple[UUID, float]]:
        (query,) = embedder.embed([text])
        ranked = sorted(
            ((d.deal_id, cosine(query, v)) for d, v in zip(deals, vectors, strict=True)),
            key=lambda pair: -pair[1],
        )
        return ranked[:3]

    return similar


async def run(args: argparse.Namespace) -> dict[str, Any]:
    settings = AiSettings()
    deals, today = load_deals()
    embedder: Embedder = (
        HashingEmbedder()
        if args.embedder == "hashing"
        else FastEmbedder(settings.embedding_model, settings.embedding_cache_dir)
    )
    similar = similarity(deals, embedder)
    cases = in_split(args.split)
    if args.limit:
        cases = cases[: args.limit]
    budget = characters_for(settings.llm_max_input_tokens)

    engine = None
    http = None
    extractor: Extractor = HeuristicExtractor()
    model = "regex-v1"
    if args.variant != "heuristic":
        engine = create_async_engine(settings.database_url)
        http = httpx.AsyncClient(timeout=settings.ollama_timeout_seconds)
        provider = build_provider(args, settings, engine, http)
        model = provider.model
        retry = RetryPolicy(settings.retry_base_seconds, 60, 6)
        client = LlmClient(
            engine,
            [provider],
            retry,
            max_input_tokens=settings.llm_max_input_tokens,
            patience_seconds=args.patience,
        )
        extractor = LlmExtractor(client)

    scored = []
    try:
        for n, case in enumerate(cases, 1):
            pages = read_pages(case.file.read_bytes(), media_type(case.file.name))
            shown = prepare(pages, embedder, budget).shown
            started = time.monotonic()
            analysis: Analysis | None
            try:
                analysis = await analyse(shown, deals, extractor, similar, today)
            except LlmUnavailableError as error:
                analysis = None
                print(f"  {case.id}: unavailable: {error}")
            one = score(case, analysis, time.monotonic() - started)
            scored.append(one)
            mark = "ok" if not one.notes else "; ".join(one.notes)
            print(f"{n:3}/{len(cases)} {case.id} {one.seconds:6.1f}s  {mark}", flush=True)
            if args.pause and analysis is not None and not analysis.extracted.cache_hit:
                await asyncio.sleep(args.pause)
    finally:
        if http is not None:
            await http.aclose()
        if engine is not None:
            await engine.dispose()

    live = [s.seconds for s in scored if not s.cache_hit and not s.unavailable]
    tokens = [s.tokens for s in scored if not s.unavailable]
    return {
        "component": "intake",
        "variant": args.variant,
        "model": model,
        "split": args.split,
        "documents": len(scored),
        "prompt": "intake_extract" if args.variant != "heuristic" else None,
        "embedder": args.embedder,
        "replayed": args.replay,
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "metrics": metrics(scored),
        "intervals_95": bootstrap(scored, metrics),
        "latency_seconds": {
            "p50": percentile(live, 0.5),
            "p95": percentile(live, 0.95),
            "measured_on": len(live),
        },
        "tokens_per_document": statistics.mean(tokens) if tokens else 0,
        "unsafe_writes": sum(s.unsafe_writes for s in scored),
        "auto_writes": 0,  # nothing reaches a target without a person approving it
        "documents_detail": [s.as_json() for s in scored],
    }


def build_provider(
    args: argparse.Namespace, settings: AiSettings, engine: Any, http: httpx.AsyncClient
) -> Provider:
    name = LlmProvider(args.variant)
    model = args.model or (
        settings.groq_model if name is LlmProvider.GROQ else settings.ollama_model
    )
    if args.replay:
        return RecordedProvider(CASSETTES, name, model)
    limits = provider_limits(settings)[name]
    gateway = Gateway(name, engine, http, limits)
    live: Provider
    if name is LlmProvider.GROQ:
        if settings.groq_api_key is None:
            raise SystemExit("GROQ_API_KEY is not set in .env")
        live = GroqProvider(
            gateway,
            settings.groq_url,
            settings.groq_api_key,
            model,
            settings.groq_reasoning_effort,
        )
    else:
        live = OllamaProvider(gateway, settings.ollama_url, model, settings.ollama_context_tokens)
    return RecordingProvider(live, CASSETTES)


def table(result: dict[str, Any]) -> str:
    lines = [
        f"{result['variant']} {result['model']} on {result['split']} ({result['documents']} docs)"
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
    lines.append(f"  {'tokens per document':28} {result['tokens_per_document']:.0f}")
    lines.append(f"  {'unsafe writes':28} {result['unsafe_writes']}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--split", choices=("train", "dev", "test"), default="dev")
    parser.add_argument("--variant", choices=("heuristic", "ollama", "groq"), default="heuristic")
    parser.add_argument("--model", help="the provider's model; the setting's by default")
    parser.add_argument("--embedder", choices=("fastembed", "hashing"), default="fastembed")
    parser.add_argument("--replay", action="store_true", help="recorded answers only")
    parser.add_argument("--limit", type=int, default=0, help="only the first N documents")
    parser.add_argument("--pause", type=float, default=0, help="seconds between live calls")
    parser.add_argument("--patience", type=float, default=600, help="seconds to keep retrying")
    parser.add_argument("--out", type=Path, help="where to write the result")
    args = parser.parse_args()
    if args.split == "test" and not args.replay:
        print("The test split is for final runs only: prompts must not be tuned on it.")
    result = asyncio.run(run(args))
    model = str(result["model"]).replace("/", "-").replace(":", "-")
    replay = "-replay" if args.replay else ""
    name = (
        f"{datetime.now(UTC).date().isoformat()}-intake-{args.variant}-{model}-{args.split}"
        f"{replay}.json"
    )
    out = args.out or RESULTS / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1, default=str) + "\n", encoding="utf-8")
    print(table(result))
    print(f"written to {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")


if __name__ == "__main__":
    main()
