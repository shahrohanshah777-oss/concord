"""The eval regression gate that CI runs: no prompt change may make an AI component worse unseen.

    uv run python -m evals.gate                     # replay each gated eval, check its result
    uv run python -m evals.gate --base origin/main  # and compare it with the base's

For every component in evals/gate.json:
1. Its eval is run again from the recorded answers. A prompt that changed without new recordings
   fails here, loudly, because its answers are missing.
2. The replay must give exactly the metrics of the result file committed with it. So the numbers
   that a change reports are the ones its prompts and code produce, not ones typed in.
3. Compared with the base branch's committed result, no key metric may fall below the base's 95%
   interval, and every count that must be zero, such as unsafe writes, must be zero.

It needs Postgres, for the client's cache and traces, as the replay tests do.
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("evals/gate.json")


def load(text: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(text)
    return found


def at(ref: str | None, path: Path) -> dict[str, Any] | None:
    """A JSON file as committed at `ref`, or as it is now. None if it isn't there."""
    if ref is None:
        full = ROOT / path
        return load(full.read_text(encoding="utf-8")) if full.exists() else None
    shown = subprocess.run(  # noqa: S603 - fixed arguments
        ["git", "show", f"{ref}:{path.as_posix()}"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return load(shown.stdout) if shown.returncode == 0 else None


def replay(entry: dict[str, Any], out: Path) -> dict[str, Any]:
    command = [sys.executable, "-m", *entry["run"], "--replay", "--out", str(out)]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)  # noqa: S603
    if done.returncode != 0:
        raise GateError(f"the replay failed:\n{done.stdout[-2000:]}\n{done.stderr[-3000:]}")
    return load(out.read_text(encoding="utf-8"))


class GateError(Exception):
    pass


def check(name: str, entry: dict[str, Any], base: dict[str, Any] | None) -> list[str]:
    """What is wrong with one component; nothing if it passes."""
    committed = at(None, Path(entry["result"]))
    if committed is None:
        return [f"{name}: {entry['result']} doesn't exist"]
    with tempfile.TemporaryDirectory() as folder:
        try:
            fresh = replay(entry, Path(folder) / "result.json")
        except GateError as error:
            return [f"{name}: {error}"]
    problems = []
    for metric in entry["metrics"]:
        if fresh["metrics"].get(metric) != committed["metrics"].get(metric):
            problems.append(
                f"{name}: {metric} replays as {fresh['metrics'].get(metric)}, but "
                f"{entry['result']} says {committed['metrics'].get(metric)}: run the eval again"
            )
    for count in entry["zero"]:
        if fresh.get(count, 0) != 0:
            problems.append(f"{name}: {count} is {fresh[count]}, and must be 0")
    if base is None:
        return problems
    for metric in entry["metrics"]:
        low = (base.get("intervals_95", {}).get(metric) or [None])[0]
        now = fresh["metrics"].get(metric)
        if low is not None and now is not None and now < low:
            problems.append(
                f"{name}: {metric} fell to {now:.3f}, below the base's interval {low:.3f}"
            )
    return problems


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", help="the git ref to compare with, such as origin/main")
    args = parser.parse_args()
    manifest = at(None, MANIFEST)
    if manifest is None:
        raise SystemExit(f"{MANIFEST} is missing")
    base_manifest = at(args.base, MANIFEST) if args.base else None
    problems = []
    for name, entry in manifest["components"].items():
        base = None
        if base_manifest and name in base_manifest["components"]:
            base = at(args.base, Path(base_manifest["components"][name]["result"]))
        found = check(name, entry, base)
        compared = "compared with the base" if base else "no base result to compare with"
        print(f"{name:10} {'ok' if not found else 'FAILED'} ({compared})", flush=True)
        problems += found
    for problem in problems:
        print(f"  {problem}")
    raise SystemExit(1 if problems else 0)


if __name__ == "__main__":
    main()
