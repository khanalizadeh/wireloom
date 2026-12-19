"""Command-line entry points for single runs and continuous service."""

import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path

from .config import ConfigError, default_registry, load_config
from .config.schemas import WireloomConfig
from .engine import run_once
from .interfaces import AdapterError
from .project import PROJECT_CONFIG, create_project, project_environment
from .publishers.console import format_delivery
from .registry import Registry, UnavailableAdapterError
from .service import serve
from .storage import StorageError
from .storage.identity import ItemIdentityError


async def _serve_cli(config: WireloomConfig, registry: Registry) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):
        signals.append(signal.SIGBREAK)

    def request_shutdown(signum, frame):
        loop.call_soon_threadsafe(stop.set)

    previous = {}
    logger = logging.getLogger("wireloom.service")
    handler = logging.StreamHandler()
    level, propagate = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        for signum in signals:
            previous[signum] = signal.signal(signum, request_shutdown)
        await serve(config, registry, stop)
    finally:
        for signum, callback in previous.items():
            signal.signal(signum, callback)
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wireloom")
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new", help="Generate a standalone Wireloom project")
    new.add_argument("project", type=Path, help="New project directory")
    new.add_argument("-s", "--source", action="append", metavar="TYPE",
                     help="Source template to include (default: hackernews)")
    new.add_argument("-p", "--publisher", action="append", metavar="TYPE",
                     help="Publisher template to include, repeat for more (default: console)")
    new.add_argument("--processor", action="append", metavar="TYPE", help="Add a feed-wide processor")
    new.add_argument("--plugin", action="append", metavar="MODULE", help="Load an installed plugin module")
    run = commands.add_parser("run", help="Run the configured feeds once")
    run.add_argument("--dry-run", action="store_true", help="Preview deliveries without publishing")
    continuous = commands.add_parser("serve", aliases=["start"], help="Run the project continuously in the foreground")
    validation = commands.add_parser("validate", help="Validate YAML without starting providers")
    for command in (run, continuous, validation):
        location = command.add_mutually_exclusive_group()
        location.add_argument("project", type=Path, nargs="?", help="Project directory (default: current directory)")
        location.add_argument("--config", type=Path, help="Path to the root YAML configuration")
    args = parser.parse_args(argv)

    try:
        if args.command == "new":
            path = create_project(
                args.project, args.source or ["hackernews"], args.publisher or ["console"],
                processors=args.processor or [], plugins=args.plugin or [],
            )
            print(f"Created {path}")
            return 0
        registry = default_registry()
        path = args.config or (args.project or Path.cwd()) / PROJECT_CONFIG
        config = load_config(path, registry=registry)
        if args.command == "validate":
            print("Configuration is valid")
            return 0
        with project_environment(path.parent):
            if args.command in ("serve", "start"):
                asyncio.run(_serve_cli(config, registry))
                return 0
            deliveries = asyncio.run(run_once(config, registry, dry_run=args.dry_run))
    except (ConfigError, AdapterError, UnavailableAdapterError, StorageError, ItemIdentityError) as error:
        print(f"wireloom: {error}", file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(f"wireloom: SQLite error for storage.path: {error}", file=sys.stderr)
        return 1
    except TimeoutError:
        print("wireloom: operation exceeded engine.request_timeout_seconds", file=sys.stderr)
        return 1

    if args.dry_run:
        for delivery in deliveries:
            print(f"[dry-run] {format_delivery(delivery.item, delivery.context)}")
        print(f"Dry run: {len(deliveries)} planned deliveries")
    return 0
