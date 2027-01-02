"""Load test: throughput and end-to-end sync lag of the running stack.

    uv run python -m tests.load.run              # needs `make up`; takes about 15 minutes
    uv run python -m tests.load.run --faults     # the same with 10% of calls to each system failing

Two measurements, each at several rates, one after the other:

1. **End to end.** Locust users change asking prices in the CRM simulator, each once a second.
   For every webhook the CRM sends, the lag is from Concord receiving it to Lists and WordPress
   confirming a write that carries the change, read from Postgres afterwards. A write carries it if
   it comes from the webhook's own job, from the job that absorbed it, or from a job created after
   the webhook arrived (Concord reads the record before it writes, so a later job sees the change).
2. **Ingress alone.** Locust sends signed CRM webhooks straight to the ingress, each a new event,
   with the worker stopped, so only verifying and storing them is measured. Locust's own numbers.

With `--faults`, 10% of the CRM's and Lists' API calls fail (500 and 503) and 10% of new
connections to WordPress are reset by Toxiproxy. The result goes to reports/load-<time>.json and
is printed as Markdown.
"""

import argparse
import csv
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import Engine, create_engine, text

from concord.settings import DatabaseSettings
from simulators.crm_sim.app import DEALS

ROOT = Path(__file__).resolve().parents[2]
LOCUSTFILE = Path(__file__).with_name("locustfile.py")
COMPOSE = ["docker", "compose", "--env-file", ".env", "-f", "ops/docker-compose.yml"]
ENV = {k: v for k, v in dotenv_values(ROOT / ".env").items() if v is not None}

LAG = text("""
with events as (
    select i.id, i.received_at, j.id as job_id, j.absorbed_by, m.deal_id
    from inbox i
    join jobs j on j.inbox_id = i.id
    join mappings m on m.system = 'crm' and m.external_id = j.resource_id
    where i.source = 'crm' and i.received_at between :start and :end
)
select e.id, t.target, extract(epoch from (
    select min(o.delivered_at)
    from outbox o left join jobs oj on oj.id = o.job_id
    where o.deal_id = e.deal_id and o.target = t.target and o.state = 'delivered'
      and (o.job_id = e.job_id or o.job_id = e.absorbed_by or oj.created_at >= e.received_at)
) - e.received_at) as lag
from events e cross join (values ('lists'), ('wordpress')) as t(target)
""")
STUCK = [
    text("""select 'job' as what, kind || ' ' || source as about, state, count(*) as n,
                   min(created_at) as oldest, max(attempts) as attempts
            from jobs where state in ('queued', 'running') group by 1, 2, 3"""),
    text("""select 'write' as what, target as about, state, count(*) as n,
                   min(created_at) as oldest, max(attempts) as attempts
            from outbox where state in ('pending', 'sending') group by 1, 2, 3"""),
    text("""select 'health' as what, system as about, breaker as state, failures as n,
                   blocked_until as oldest, failed_probes as attempts from target_health"""),
]
WAITING = text("""
select (select count(*) from jobs where state in ('queued', 'running'))
     + (select count(*) from outbox where state in ('pending', 'sending'))
""")


def port(name: str, default: str) -> str:
    return os.environ.get(name, ENV.get(name, default))


def url(name: str, default: str) -> str:
    return f"http://127.0.0.1:{port(name, default)}"


def create_deals(crm: httpx.Client, engine: Engine, count: int) -> list[str]:
    """Listed deals, synced to every system before the load starts."""
    ids = []
    for number in range(count):
        deal = {
            "dealname": f"{number} Load Test Ave",
            "dealstage": "listed",
            "street": f"{number} Load Test Ave",
            "city": "Austin",
            "state": "TX",
            "zip": "78701",
            "amount": "450000",
            "owner_email": "load@example.com",
        }
        response = crm.post("/_chaos/human-creates", json={"properties": deal})
        response.raise_for_status()
        ids.append(str(response.json()["id"]))
    wait_quiet(engine, 600)
    return ids


def wait_quiet(engine: Engine, within: float) -> float:
    """Seconds until nothing waits, three checks in a row; the limit if it never happens."""
    start, calm = time.monotonic(), 0
    while time.monotonic() - start < within:
        with engine.connect() as db:
            calm = calm + 1 if db.scalar(WAITING) == 0 else 0
        if calm >= 3:
            return time.monotonic() - start - 2
        time.sleep(1)
    return within


def locust(user: str, host: str, rate: int, seconds: int, ids: list[str]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as folder:
        prefix = Path(folder) / "run"
        environment = os.environ | ENV | {"LOAD_CRM_IDS": ",".join(ids)}
        subprocess.run(  # noqa: S603 - fixed arguments
            [
                sys.executable,
                "-m",
                "locust",
                "-f",
                str(LOCUSTFILE),
                user,
                "--headless",
                "--host",
                host,
                "--users",
                str(rate),
                "--spawn-rate",
                str(rate),
                "--run-time",
                f"{seconds}s",
                "--csv",
                str(prefix),
                "--only-summary",
                "--stop-timeout",
                "5",
                "--loglevel",
                "WARNING",
            ],
            env=environment,
            check=False,  # Locust exits 1 when a request failed, which the numbers already show
            cwd=ROOT,
            timeout=seconds + 120,
        )
        with (prefix.parent / "run_stats.csv").open() as stats:
            row = next(r for r in csv.DictReader(stats) if r["Name"] == "Aggregated")
    return {
        "requests": int(row["Request Count"]),
        "failures": int(row["Failure Count"]),
        "requests_per_second": round(float(row["Requests/s"]), 1),
        "response_ms": {
            p: float(row[c]) for p, c in (("p50", "50%"), ("p95", "95%"), ("p99", "99%"))
        },
    }


def percentiles(values: list[float]) -> dict[str, float | None]:
    if len(values) < 2:
        return {"p50": None, "p95": None, "p99": None, "max": max(values, default=None)}
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    return {
        "p50": round(cuts[49], 2),
        "p95": round(cuts[94], 2),
        "p99": round(cuts[98], 2),
        "max": round(max(values), 2),
    }


def end_to_end(engine: Engine, ids: list[str], rate: int, seconds: int) -> dict[str, Any]:
    start = datetime.now(UTC)
    load = locust("CrmEditor", url("CRM_SIM_PORT", "8081"), rate, seconds, ids)
    end = datetime.now(UTC)
    drained = wait_quiet(engine, 900)
    stuck = what_waits(engine) if drained >= 900 else []
    with engine.connect() as db:
        rows = db.execute(LAG, {"start": start, "end": end}).all()
    by_event: dict[int, list[float | None]] = {}
    per_target: dict[str, list[float]] = {"lists": [], "wordpress": []}
    for event, target, lag in rows:
        by_event.setdefault(event, []).append(None if lag is None else float(lag))
        if lag is not None:
            per_target[target].append(float(lag))
    complete = [
        max(lag for lag in lags if lag is not None)
        for lags in by_event.values()
        if all(lag is not None for lag in lags)
    ]
    return {
        "offered_edits_per_second": rate,
        "edits": load["requests"],
        "webhooks": len(by_event),
        "synced": len(complete),
        "not_synced": len(by_event) - len(complete),
        "synced_per_second": round(len(complete) / (end - start).total_seconds(), 2),
        "drain_seconds_after_load": round(drained, 1),
        "lag_seconds": percentiles(complete),
        "lag_seconds_by_target": {t: percentiles(v) for t, v in per_target.items()},
        "still_waiting": stuck,
    }


def what_waits(engine: Engine) -> list[dict[str, Any]]:
    """What hasn't finished, and each target's breaker, for a drain that ran out of time."""
    with engine.connect() as db:
        rows = [row._asdict() for query in STUCK for row in db.execute(query)]
    return [{k: str(v) if isinstance(v, datetime) else v for k, v in r.items()} for r in rows]


def ingress_alone(ids: list[str], rate: int, seconds: int) -> dict[str, Any]:
    """Locust's counts, and the time to answer as the ingress measured it.

    Locust's own response times include its waiting for a turn on this machine's 4 shared CPUs,
    which made them several times the server's at low rates; they are kept, under `locust`.
    """
    before = webhook_buckets()
    load = locust("CrmWebhooks", url("CONCORD_PORT", "8000"), rate, seconds, ids)
    after = webhook_buckets()
    served = {bound: after[bound] - before.get(bound, 0) for bound in after}
    return {
        "offered_webhooks_per_second": rate,
        # Locust's rate counts the requests answered 503 too: those weren't stored.
        "stored_per_second": round(
            load["requests_per_second"] * (1 - load["failures"] / max(load["requests"], 1)), 1
        ),
        "failures": load["failures"],
        "answer_ms": {
            name: round(1000 * quantile(served, q), 1)
            for name, q in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))
        },
        "locust": load,
    }


def webhook_buckets() -> dict[float, float]:
    """The ingress's histogram of answer times for CRM webhooks: upper bound -> count."""
    metrics = httpx.get(f"{url('CONCORD_PORT', '8000')}/metrics", timeout=10).text
    buckets = {}
    for family in text_string_to_metric_families(metrics):
        if family.name == "concord_webhook_seconds":
            for sample in family.samples:
                if sample.name.endswith("_bucket") and sample.labels.get("source") == "crm":
                    buckets[float(sample.labels["le"])] = sample.value
    return buckets


def quantile(buckets: dict[float, float], q: float) -> float:
    """As Prometheus's histogram_quantile: linear within the bucket the rank falls in."""
    bounds = sorted(buckets)
    total = buckets[bounds[-1]]
    if total == 0:
        return float("nan")
    rank, lower, below = q * total, 0.0, 0.0
    for bound in bounds:
        if buckets[bound] >= rank:
            if bound == float("inf"):
                return lower
            inside = buckets[bound] - below
            return lower + (bound - lower) * ((rank - below) / inside if inside else 0)
        lower, below = bound, buckets[bound]
    return lower


def faults(on: bool) -> None:
    crm, lists, toxiproxy = (
        url("CRM_SIM_PORT", "8081"),
        url("LISTS_SIM_PORT", "8082"),
        url("TOXIPROXY_PORT", "8474"),
    )
    with httpx.Client(timeout=10) as http:
        if on:
            http.post(f"{crm}/_chaos", json={"error_rate": 0.1, "seed": 1}).raise_for_status()
            lists_faults = {"error_rate": 0.1, "error_status": 503, "seed": 2}
            http.post(f"{lists}/_chaos", json=lists_faults).raise_for_status()
            reset = {"name": "reset", "type": "reset_peer", "toxicity": 0.1, "attributes": {}}
            http.post(f"{toxiproxy}/proxies/wordpress/toxics", json=reset).raise_for_status()
        else:
            http.delete(f"{crm}/_chaos")
            http.delete(f"{lists}/_chaos")
            http.post(f"{toxiproxy}/reset")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--faults", action="store_true", help="10%% of calls to each system fail")
    parser.add_argument("--rates", default="2,4,6,8,10", help="edits per second, end to end")
    parser.add_argument("--ingress-rates", default="100,200,400", help="webhooks per second")
    parser.add_argument("--seconds", type=int, default=60, help="how long each rate lasts")
    parser.add_argument("--deals", type=int, default=50)
    args = parser.parse_args()

    os.environ.setdefault("POSTGRES_HOST", "127.0.0.1")
    engine = create_engine(DatabaseSettings().database_url)
    headers = {"Authorization": f"Bearer {ENV['CRM_API_TOKEN']}"}
    result: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "faults": "10% of CRM and Lists calls fail; 10% of WordPress connections reset"
        if args.faults
        else "none",
        "machine": {
            "cpu": _cpu(),
            "cpus_available": os.cpu_count(),
            "memory_gib": _memory_gib(),
            "system": platform.platform(),
        },
        "seconds_per_rate": args.seconds,
        "deals": args.deals,
    }
    with httpx.Client(base_url=url("CRM_SIM_PORT", "8081"), headers=headers, timeout=30) as crm:
        print(f"creating {args.deals} listed deals and waiting until they are synced", flush=True)
        ids = create_deals(crm, engine, args.deals)
        assert crm.get(DEALS, params={"limit": 1}).is_success
        faults(args.faults)
        try:
            result["end_to_end"] = []
            for rate in (int(r) for r in args.rates.split(",")):
                print(f"end to end: {rate} edits a second for {args.seconds}s", flush=True)
                result["end_to_end"].append(end_to_end(engine, ids, rate, args.seconds))
                print("  ", json.dumps(result["end_to_end"][-1]["lag_seconds"]), flush=True)
        finally:
            faults(on=False)
    subprocess.run([*COMPOSE, "stop", "worker"], check=True, cwd=ROOT)  # noqa: S603
    try:
        result["ingress"] = []
        for rate in (int(r) for r in args.ingress_rates.split(",")):
            print(f"ingress alone: {rate} webhooks a second for {args.seconds}s", flush=True)
            result["ingress"].append(ingress_alone(ids, rate, args.seconds))
            print("  ", json.dumps(result["ingress"][-1]), flush=True)
    finally:
        subprocess.run([*COMPOSE, "start", "worker"], check=True, cwd=ROOT)  # noqa: S603
    print("waiting for the worker to work through the stored webhooks", flush=True)
    result["ingress_backlog_drain_seconds"] = round(wait_quiet(engine, 1800), 1)

    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%M")
    out = ROOT / "reports" / f"load-{stamp}{'-faults' if args.faults else ''}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(as_markdown(result))
    print(f"written to {out.relative_to(ROOT)}")


def as_markdown(result: dict[str, Any]) -> str:
    lines = [
        f"Faults: {result['faults']}. {result['seconds_per_rate']}s per rate, "
        f"{result['deals']} deals. {result['machine']['cpu']}, "
        f"{result['machine']['cpus_available']} CPUs, {result['machine']['memory_gib']} GiB.",
        "",
        "| Edits/s offered | Webhooks | Synced/s | Lag p50 | p95 | p99 | max | Drain after |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for run in result["end_to_end"]:
        lag = run["lag_seconds"]
        lines.append(
            f"| {run['offered_edits_per_second']} | {run['webhooks']} | {run['synced_per_second']} "
            f"| {lag['p50']} s | {lag['p95']} s | {lag['p99']} s | {lag['max']} s "
            f"| {run['drain_seconds_after_load']} s |"
        )
    lines += [
        "",
        "| Webhooks/s offered | Stored/s | Failed | Answer p50 | p95 | p99 |",
        "|---|---|---|---|---|---|",
    ]
    for run in result["ingress"]:
        ms = run["answer_ms"]
        lines.append(
            f"| {run['offered_webhooks_per_second']} | {run['stored_per_second']} "
            f"| {run['failures']} | {ms['p50']} ms | {ms['p95']} ms | {ms['p99']} ms |"
        )
    return "\n".join(lines)


def _cpu() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def _memory_gib() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal"):
                return round(int(line.split()[1]) / 1024 / 1024, 1)
    except OSError:
        pass
    return None


if __name__ == "__main__":
    main()
