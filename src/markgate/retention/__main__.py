"""Retention CLI, run from the application directory (/app in the image), e.g.:

    docker exec markgate python -m retention sync
    docker exec markgate python -m retention stats --since 2026-12-01
    docker exec markgate python -m retention purge --dry-run
    docker exec markgate python -m retention purge --dry-run --doc-days 7 --image-days 14
    docker exec markgate python -m retention purge
    docker exec markgate python -m retention rebuild
    docker exec markgate python -m retention runs
    docker exec markgate python -m retention runs 20261220T030000Z-1a2b3c

`sync`, `purge` and `rebuild` are runs of the daily job, under the same lock as every
instance's daily trigger: they refuse to run while another run is in progress. `runs` lists the
latest runs (daily, admin or CLI), or prints one run's report.
`--now` (ISO date) moves the purge cutoffs only, for tests: dates and clock checks keep the
Redis clock.
"""

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime

from config.settings import setup_logging
from retention import display, job, stats
from retention.purge import Periods
from storage import lifespan, s3_is_active


def _days(value: str) -> int:
    """A manual purge's retention period: 0 purges all that was requested before the purge."""
    days = int(value)
    if days < 0:
        raise argparse.ArgumentTypeError("0 or more days")
    return days


def _count(value: str) -> int:
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("at least 1")
    return count


def _iso(value: str) -> float:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


async def _main(args: argparse.Namespace) -> int:
    async with lifespan():  # no app: the CLI only needs the clients
        if not s3_is_active():
            print(
                "S3 cache disabled (s3_cache_enabled = false): the retention index lives on S3.",
                file=sys.stderr,
            )
            return 1
        try:
            if args.command == "sync":
                result = await job.run_job()
            elif args.command == "purge":
                result = await job.run_job(
                    purge=True,
                    dry_run=args.dry_run,
                    force=args.force,
                    periods=Periods.of(
                        args.doc_days, args.image_days, args.failed_days
                    ),
                    now=_iso(args.now) if args.now else None,
                )
            elif args.command == "rebuild":
                result = await job.run_job(rebuild_index=True)
            elif args.command == "runs" and args.run_id:
                result = await job.get_run(args.run_id)
                if result is None:
                    print(f"No run {args.run_id!r}.", file=sys.stderr)
                    return 1
            elif args.command == "runs":
                result = await job.list_runs(args.limit)
                if result is None:
                    print("No retention index yet.", file=sys.stderr)
                    return 1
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
    print(json.dumps(display.readable(result), indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m retention", description="MarkGate cache retention"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "sync",
        help="merge the access buffer (Redis) into the index (S3); deletes nothing",
    )
    purge = commands.add_parser(
        "purge",
        help="sync, then delete what hasn't been requested for the retention periods",
    )
    purge.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be deleted, delete nothing",
    )
    purge.add_argument(
        "--force",
        action="store_true",
        help="purge even when more than retention_max_purge_fraction of the cache is "
        "expired (that safety stop is there for a clock gone wrong)",
    )
    for name, setting in (
        ("doc", "retention_doc_days"),
        ("image", "retention_image_days"),
        ("failed", "retention_failed_days"),
    ):
        purge.add_argument(
            f"--{name}-days",
            type=_days,
            metavar="N",
            help=f"retention period for this purge, 0 = all (default: the setting {setting})",
        )
    purge.add_argument(
        "--now", help="ISO date the purge cutoffs are computed from (tests)"
    )
    commands.add_parser(
        "rebuild",
        help="rebuild the index from a full listing of the cache, then sync",
    )
    runs = commands.add_parser(
        "runs",
        help="list the latest runs (daily, admin or CLI), or print one run's report",
    )
    runs.add_argument(
        "run_id", nargs="?", help="the run whose report to print (default: list)"
    )
    runs.add_argument(
        "--limit",
        type=_count,
        default=20,
        metavar="N",
        help="how many runs to list (default: 20)",
    )
    stat = commands.add_parser(
        "stats", help="cache gain, purge cost and gain, as of the last sync"
    )
    stat.add_argument(
        "--since",
        help="count from this UTC day on, e.g. 2026-12-01 (an ISO date-time with an offset "
        "is accepted too)",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    setup_logging()
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
