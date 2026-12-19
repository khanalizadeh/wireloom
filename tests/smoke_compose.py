"""Build and exercise an isolated, network-free Compose deployment."""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from shutil import copytree
from uuid import uuid4

import yaml

ROOT = Path(__file__).resolve().parents[1]
DATABASE = "file:/app/data/wireloom.sqlite3?mode=ro"
DATABASE_CHECK = f"""
import os
import sqlite3
from importlib.metadata import metadata

assert os.geteuid() == 10001
assert metadata('wireloom')['License-Expression'] == 'MIT'
with sqlite3.connect({DATABASE!r}, uri=True) as db:
    assert db.execute('PRAGMA quick_check').fetchone() == ('ok',)
    assert db.execute('SELECT status, COUNT(*) FROM delivery_attempts GROUP BY status').fetchall() == [
        ('succeeded', 4),
    ]
    assert db.execute('SELECT COUNT(*) FROM pending_deliveries').fetchone() == (0,)
"""


def _wait_for_events(container, expected_deliveries):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True, check=True, timeout=10)
        events = [json.loads(line)["event"] for line in (logs.stdout + "\n" + logs.stderr).splitlines()
                  if line.startswith('{"event":')]
        if "source_polled" in events and events.count("delivery_succeeded") >= expected_deliveries:
            return events
        time.sleep(0.25)
    raise RuntimeError(f"Fixture service did not finish its expected work in container {container}")


def smoke(override, config_dir):
    project = f"wireloom-smoke-{uuid4().hex[:12]}"
    environment = os.environ | {
        "WIRELOOM_CONFIG_DIR": config_dir.as_posix(),
        "WIRELOOM_ENV_FILE": "./.env.example",
    }
    command = ["docker", "compose", "--env-file", ".env.example", "--project-name", project,
               "-f", "compose.yaml", "-f", str(override)]

    def compose(*args, capture=False, timeout=60):
        result = subprocess.run([*command, *args], cwd=ROOT, env=environment, text=True,
                                check=True, capture_output=capture, timeout=timeout)
        return result.stdout.strip() if capture else ""

    try:
        compose("config", "--quiet")
        compose("build", timeout=600)
        compose("run", "--rm", "--no-deps", "-T", "--entrypoint", "/bin/sh", "wireloom", "-c",
                "wireloom new /tmp/news -s hackernews -p telegram -p console && wireloom validate /tmp/news")
        compose("run", "--rm", "--no-deps", "-T", "wireloom", "validate", "--config", "/app/config/wireloom.yaml")
        preview = compose("run", "--rm", "--no-deps", "-T", "wireloom", "run", "--config", "/app/config/wireloom.yaml",
                          "--dry-run", capture=True)
        if not preview.endswith("Dry run: 4 planned deliveries"):
            raise RuntimeError(f"Unexpected fixture preview\n{preview}")

        compose("up", "--no-build", "-d", "wireloom")
        first = compose("ps", "-q", "wireloom", capture=True)
        _wait_for_events(first, expected_deliveries=4)
        compose("exec", "-T", "wireloom", "python", "-c", DATABASE_CHECK)
        compose("stop", "wireloom")
        stopped = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.ExitCode}}", first], text=True, timeout=10,
        ).strip()
        if stopped != "0":
            raise RuntimeError(f"Fixture service did not shut down cleanly (exit {stopped})")

        compose("up", "--no-build", "--force-recreate", "-d", "wireloom")
        second = compose("ps", "-q", "wireloom", capture=True)
        if first == second:
            raise RuntimeError("The container was not recreated")
        _wait_for_events(second, expected_deliveries=0)
        compose("exec", "-T", "wireloom", "python", "-c", DATABASE_CHECK)
        compose("stop", "wireloom")
        compose("run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "wireloom", "-c", DATABASE_CHECK)

        repeat = compose("run", "--rm", "--no-deps", "-T", "wireloom", "run", "--config", "/app/config/wireloom.yaml",
                         capture=True)
        if repeat:
            raise RuntimeError(f"Restart repeated fixture deliveries\n{repeat}")
        print("Compose smoke test passed: four deliveries persisted across recreation with zero duplicates.")
    finally:
        # This project name and its volume belong only to this smoke test.
        compose("down", "--volumes", "--rmi", "local")


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory(prefix="wireloom-compose-") as temporary:
            directory = Path(temporary)
            override = directory / "compose.offline.yaml"
            override.write_text("services:\n  wireloom:\n    network_mode: none\n", encoding="utf-8")
            config_dir = copytree(ROOT / "examples" / "local-demo", directory / "config",
                                  ignore=lambda _path, names: {"data"} & set(names))
            root = config_dir / "wireloom.yaml"
            config = yaml.safe_load(root.read_text(encoding="utf-8"))
            config["storage"]["path"] = "/app/data/wireloom.sqlite3"
            root.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
            smoke(override, config_dir)
    except subprocess.CalledProcessError as error:
        if error.stderr:
            print(error.stderr, file=sys.stderr, end="")
        raise
