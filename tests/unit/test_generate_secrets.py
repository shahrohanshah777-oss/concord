"""`make secrets` must fill in placeholders, keep existing values and print no secret."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
SH = shutil.which("sh")

pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX shell")


def generate(example: Path, target: Path) -> str:
    assert SH is not None
    result = subprocess.run(  # noqa: S603
        [SH, "ops/generate-secrets.sh", example.as_posix(), target.as_posix()],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout + result.stderr


def read_env(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def test_every_placeholder_becomes_a_distinct_random_value(tmp_path: Path) -> None:
    example = ROOT / ".env.example"
    target = tmp_path / ".env"

    output = generate(example, target)

    expected, actual = read_env(example), read_env(target)
    assert actual.keys() == expected.keys()
    secrets = [actual[name] for name, value in expected.items() if value == "change-me"]
    assert secrets
    assert all(re.fullmatch(r"[0-9a-f]{64}", secret) for secret in secrets)
    assert len(set(secrets)) == len(secrets)
    assert not any(secret in output for secret in secrets)


def test_rerun_changes_nothing(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    generate(ROOT / ".env.example", target)
    before = target.read_text()

    generate(ROOT / ".env.example", target)

    assert target.read_text() == before


def test_existing_values_survive_while_gaps_are_filled(tmp_path: Path) -> None:
    example = tmp_path / "example"
    example.write_text("KEPT=change-me\nCOPIED=change-me\nNEW=change-me\nPLAIN=1\n")
    target = tmp_path / ".env"
    target.write_text("KEPT=mine\nCOPIED=change-me\nEXTRA=only-here")

    generate(example, target)

    env = read_env(target)
    assert env["KEPT"] == "mine"
    assert env["EXTRA"] == "only-here"
    assert env["PLAIN"] == "1"
    assert re.fullmatch(r"[0-9a-f]{64}", env["COPIED"])
    assert re.fullmatch(r"[0-9a-f]{64}", env["NEW"])


def test_no_temporary_file_is_left_behind(tmp_path: Path) -> None:
    generate(ROOT / ".env.example", tmp_path / ".env")

    assert [path.name for path in tmp_path.iterdir()] == [".env"]
