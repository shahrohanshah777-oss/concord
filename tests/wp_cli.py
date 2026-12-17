"""Runs WP-CLI inside the stack, for what a person or another plugin could do to WordPress."""

import subprocess

COMPOSE = ("docker", "compose", "--env-file", ".env", "-f", "ops/docker-compose.yml")


def wp(*arguments: str) -> str:
    command = [*COMPOSE, "exec", "-T", "wordpress-cron", "wp", *arguments]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def posts_for(deal_id: object) -> list[str]:
    """The ids of every post that belongs to a deal. Asks WordPress, not our plugin."""
    columns = ("--post_type=property", "--post_status=any,trash", "--fields=ID,guid")
    rows = wp("post", "list", *columns, "--format=csv").splitlines()[1:]
    return [post_id for post_id, guid in (row.split(",") for row in rows) if str(deal_id) in guid]
