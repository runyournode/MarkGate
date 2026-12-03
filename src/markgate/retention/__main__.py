"""Retention CLI, run from the application directory (/app in the image), e.g.:

    docker exec markgate python -m retention run --dry-run
    docker exec markgate python -m retention run --purge
    docker exec markgate python -m retention rebuild
    docker exec markgate python -m retention stats --since 2027-01-01

`run` is the daily job (flush, then purge per --purge / RETENTION_ENABLED). It takes the same
lock as every instance's daily trigger: it refuses to run while another run is in progress.
`--now` (ISO date) moves the purge cutoffs only, for tests: dates and clock checks keep the
Redis clock.
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime

from config.settings import setup_logging
from retention import job, stats
from storage import lifespan


def _iso(value: str) -> float:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


async def _main(args: argparse.Namespace) -> int:
    async with lifespan(None):  # type: ignore[arg-type]  # the app isn't used
        try:
            if args.command == "run":
                result = await job.run_job(
                    purge=args.purge,
                    dry_run=args.dry_run,
                    force=args.force,
                    now=_iso(args.now) if args.now else None,
                )
            elif args.command == "rebuild":
                result = await job.run_job(purge=False, rebuild_index=True)
            else:
                index = await job.read_index()
                if index is None:
                    print("No retention index yet.", file=sys.stderr)
                    return 1
                try:
                    result = stats.compute(
                        index, _iso(args.since) if args.since else None
                    )
                finally:
                    index.close()
        except job.JobBusy:
            print("A retention run is in progress.", file=sys.stderr)
            return 2
    print(json.dumps(result, indent=2, default=str))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m retention", description="MarkGate cache retention"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "run", help="flush the access buffer, then purge if enabled"
    )
    run.add_argument(
        "--purge",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="purge (default: RETENTION_ENABLED)",
    )
    run.add_argument(
        "--dry-run",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="report only (default: RETENTION_DRY_RUN)",
    )
    run.add_argument(
        "--force",
        action="store_true",
        help="lift the max-purge-fraction breaker (not the clock checks)",
    )
    run.add_argument(
        "--now", help="ISO date the purge cutoffs are computed from (tests)"
    )
    commands.add_parser(
        "rebuild", help="rebuild the index from a full listing of the cache"
    )
    stat = commands.add_parser("stats", help="cache gain, purge cost and gain")
    stat.add_argument("--since", help="ISO date (UTC if no offset)")
    setup_logging()
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
