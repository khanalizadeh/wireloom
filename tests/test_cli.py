import subprocess
import sys
from pathlib import Path

import pytest
import yaml


@pytest.fixture
def cli_config(tmp_path):
    example = Path(__file__).parents[1] / "examples" / "single-run.yaml"
    document = yaml.safe_load(example.read_text(encoding="utf-8"))
    database = tmp_path / "state" / "wireloom.sqlite3"
    document["storage"] = {"path": str(database)}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return config, database


def _run_cli(config, *, dry_run=False):
    args = [sys.executable, "-m", "wireloom", "run", "--config", str(config)]
    if dry_run:
        args.append("--dry-run")
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=15)


@pytest.mark.parametrize("dry_run", [False, True])
def test_cli_runs_example(dry_run, cli_config):
    config, database = cli_config
    result = _run_cli(config, dry_run=dry_run)

    expected = [
        "[tech_preview] technology: Python on Linux (https://example.test/python-linux)",
        "[general_preview] general: Python on Linux (https://example.test/python-linux)",
        "[general_preview] general: A practical Linux backup guide (https://example.test/backups)",
        "[general_preview] general: Sponsored Python tooling (https://example.test/sponsored)",
    ]
    if dry_run:
        expected = [f"[dry-run] {line}" for line in expected] + ["Dry run: 4 planned deliveries"]
    assert result.stdout.splitlines() == expected
    assert result.stderr == ""
    assert database.exists() != dry_run


def test_cli_deduplicates_across_processes_and_treats_renames_as_new_destinations(cli_config):
    config, database = cli_config
    assert len(_run_cli(config).stdout.splitlines()) == 4
    assert _run_cli(config).stdout == ""
    contents = database.read_bytes()
    assert _run_cli(config, dry_run=True).stdout.splitlines() == ["Dry run: 0 planned deliveries"]
    assert database.read_bytes() == contents

    config.write_text(config.read_text(encoding="utf-8").replace("tech_preview", "renamed"), encoding="utf-8")
    assert _run_cli(config).stdout.splitlines() == [
        "[renamed] technology: Python on Linux (https://example.test/python-linux)",
    ]


_EXAMPLES = Path(__file__).parents[1] / "examples"


@pytest.mark.parametrize("example", sorted([*_EXAMPLES.glob("*.yaml"), *_EXAMPLES.glob("*/wireloom.yaml")]),
                         ids=lambda path: path.relative_to(_EXAMPLES).as_posix())
def test_validate_accepts_examples_without_provider_credentials(example, tmp_path, monkeypatch):
    for name in ("WIRELOOM_TELEGRAM_TOKEN", "WIRELOOM_REDDIT_CLIENT_ID", "WIRELOOM_REDDIT_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    result = subprocess.run([sys.executable, "-m", "wireloom", "validate", "--config", str(example)],
                            cwd=tmp_path, capture_output=True, text=True, check=True, timeout=15)
    assert result.stdout.splitlines() == ["Configuration is valid"]
    assert result.stderr == ""
    assert not list(tmp_path.iterdir())


def test_validate_reports_invalid_configuration(tmp_path):
    config = tmp_path / "bad.yaml"
    config.write_text("version: 2\n", encoding="utf-8")
    result = subprocess.run([sys.executable, "-m", "wireloom", "validate", "--config", str(config)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "version: expected the integer 1" in result.stderr
