"""Reproducible benchmark of the queue's claim (IDX_03 "Claiming", D18).

Seeds a lane with N queued jobs spread over P partitions, R running jobs and a
claim history (so partitions have turns), then measures ``claim_jobs``:

- one claimer, back to back, for each claim limit;
- C claimers in separate processes, starting together, for each claim limit,
  back to back and with a 0-2 s think time between claims.

Every claimed job is put back in the queue right after its claim (outside the
timed call), so the queue keeps its size and its partitions keep their turns.

Each queued job holds its file's fence, as enqueue leaves it, and gets it back
when put back. ``--fences none`` seeds them without: every claim then creates
the fence first, the path of a replacement whose fence was released, the
claim's slowest.
Each run checks that it claimed jobs (seeded without their partition's id,
jobs are orphans no claim takes), that no ``(job, attempt)`` was claimed
twice and that no claim
raised (a deadlock would). Targets (decided 2026-12-03, D18): one claimer p95
under 20 ms at 10k and 100k queued; 50 claimers p95 under 250 ms.

    python tests/load/claim_benchmark.py --dsn postgresql://.../db --sizes 10000,100000

The database must be migrated (alembic head), or pass ``--migrate`` to create
it and run the migrations first; the seed uses its own partitions (``bench-*``)
and removes them first. ``CLAIM_BENCH_DSN=postgresql://.../db pytest
tests/load/test_claim_benchmark.py`` runs it as a test, with its targets.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path

_OPENRAG = Path(__file__).resolve().parents[2] / "openrag"
if str(_OPENRAG) not in sys.path:
    sys.path.insert(0, str(_OPENRAG))

import asyncpg  # noqa: E402

LANE = "cpu"
SINGLE_TARGET_MS = 20.0
CONCURRENT_TARGET_MS = 250.0


def _percentile(samples: list[float], fraction: float) -> float:
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _summary(samples: list[float]) -> dict[str, float]:
    return {
        "count": len(samples),
        "p50_ms": round(statistics.median(samples), 2),
        "p95_ms": round(_percentile(samples, 0.95), 2),
        "p99_ms": round(_percentile(samples, 0.99), 2),
        "max_ms": round(max(samples), 2),
    }


async def migrate(dsn: str) -> None:
    """Create the database if needed and bring it to the alembic head, as the API does."""
    import urllib.parse

    from core.config.infrastructure import RDBConfig
    from services.storage.postgres_store import PostgresStore

    parts = urllib.parse.urlparse(dsn)
    database = parts.path.lstrip("/")
    admin = await asyncpg.connect(parts._replace(path="/postgres").geturl())
    try:
        if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", database):
            await admin.execute(f'CREATE DATABASE "{database}"')
    finally:
        await admin.close()
    store = PostgresStore(
        RDBConfig(
            host=parts.hostname or "localhost",
            port=parts.port or 5432,
            user=parts.username or "postgres",
            password=parts.password or "",
            database=database,
            pool_min_size=1,
            pool_max_size=2,
        ),
        run_migrations=True,
    )
    await store.initialize()
    await store.shutdown()


async def seed(dsn: str, *, queued: int, partitions: int, running: int, history: int, fences: bool = True) -> None:
    """A lane with ``queued`` jobs over ``partitions`` partitions, ``running`` running, and a claim history."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("DELETE FROM file_fences WHERE partition_name LIKE 'bench-%'")
        await conn.execute("DELETE FROM jobs WHERE partition LIKE 'bench-%'")
        await conn.execute("DELETE FROM partitions WHERE partition LIKE 'bench-%'")
        await conn.execute(
            """
            INSERT INTO partitions (partition, created_at)
            SELECT 'bench-' || g, now() - interval '1 day' FROM generate_series(1, $1) g
            """,
            partitions,
        )
        await conn.execute(
            """
            INSERT INTO jobs (id, partition, partition_id, file_id, status, lane, created_at, available_at,
                              updated_at)
            SELECT 'bench-q-' || g, p.partition, p.id, 'bench-f-' || g, 'QUEUED', $3,
                   now() - interval '2 hours' + g * interval '1 millisecond',
                   now() - interval '2 hours', now()
              FROM generate_series(1, $1) g
              JOIN partitions p ON p.partition = 'bench-' || (1 + g % $2)
            """,
            queued,
            partitions,
            LANE,
        )
        await conn.execute(
            """
            INSERT INTO jobs (id, partition, partition_id, file_id, status, lane, lease_owner, lease_expires_at,
                              heartbeat_at, claimed_at, attempt, created_at, updated_at, started_at)
            SELECT 'bench-r-' || g, p.partition, p.id, 'bench-rf-' || g, 'SERIALIZING', $3,
                   'bench-other-' || (g % 20), now() + interval '1 day', now(),
                   now() - (g % 90) * interval '1 second', 1, now() - interval '3 hours', now(), now()
              FROM generate_series(1, $1) g
              JOIN partitions p ON p.partition = 'bench-' || (1 + g % $2)
            """,
            running,
            partitions,
            LANE,
        )
        # Settled history: half the partitions have a last claim, the others
        # count their turn from their oldest queued job.
        await conn.execute(
            """
            INSERT INTO jobs (id, partition, partition_id, file_id, status, lane, claimed_at, attempt, created_at,
                              completed_at, updated_at)
            SELECT 'bench-h-' || g, p.partition, p.id, 'bench-hf-' || g, 'COMPLETED', $3,
                   now() - (g % 3600) * interval '1 second', 1, now() - interval '4 hours', now(), now()
              FROM generate_series(1, $1) g
              JOIN partitions p ON p.partition = 'bench-' || (1 + (g * 2) % $2)
            """,
            history,
            partitions,
            LANE,
        )
        if fences:
            # Enqueue takes the file's fence for its job (holder: the job), and
            # a running job keeps it under its lease.
            await conn.execute(
                """
                INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
                SELECT partition, file_id, 'index', id, COALESCE(lease_expires_at, now() + interval '1 day')
                  FROM jobs
                 WHERE partition LIKE 'bench-%' AND status IN ('QUEUED', 'SERIALIZING')
                """
            )
        # VACUUM, not only ANALYZE: the deletes above leave the previous seed's
        # rows dead, 100k of them after a 100k run, and every claim would read
        # past them until autovacuum came by. A queue in use has no such mass.
        for table in ("jobs", "file_fences", "partitions"):
            await conn.execute(f"VACUUM ANALYZE {table}")
    finally:
        await conn.close()


async def _put_back(conn: asyncpg.Connection, ids: list[str], *, fences: bool = True) -> None:
    """Return claimed jobs to the queue, fence before job as the claim locks them.

    With ``fences``, each job keeps its fence, as a queued job holds it;
    without, the fence goes, as the seed left the job.
    """
    if not ids:
        return
    async with conn.transaction():
        # By the fences' key, (partition, file), read from the jobs: holder_id
        # has no index, and a scan of 100k fences per claim would load the
        # database the claims are timed on.
        if fences:
            await conn.execute(
                """
                UPDATE file_fences f SET expires_at = now() + interval '1 day'
                  FROM jobs j
                 WHERE j.id = ANY($1::text[])
                   AND f.partition_name = j.partition AND f.file_id = j.file_id AND f.holder_id = j.id
                """,
                ids,
            )
        else:
            await conn.execute(
                """
                DELETE FROM file_fences f
                 USING jobs j
                 WHERE j.id = ANY($1::text[])
                   AND f.partition_name = j.partition AND f.file_id = j.file_id AND f.holder_id = j.id
                """,
                ids,
            )
        await conn.execute(
            """
            UPDATE jobs SET status = 'QUEUED', lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL
             WHERE id = ANY($1::text[])
            """,
            ids,
        )


async def claim_loop(
    dsn: str,
    *,
    owner: str,
    limit: int,
    claims: int,
    think_max: float,
    start_at: float | None,
    warmup: int = 0,
    fences: bool = True,
) -> dict:
    """Claim ``claims`` times; returns the timings and every ``(job, attempt)`` claimed."""
    from services.persistence.job_repo import PgJobRepository

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    reset = await asyncpg.connect(dsn)
    repository = PgJobRepository(lambda: pool)
    timings: list[float] = []
    claimed: list[tuple[str, int]] = []
    errors: list[str] = []
    try:
        for _ in range(warmup):
            jobs = await repository.claim_jobs(lanes=[LANE], limit=limit, owner=owner, lease_seconds=90)
            await _put_back(reset, [job.id for job in jobs], fences=fences)
        if start_at is not None:
            await asyncio.sleep(max(0.0, start_at - time.time()))
        for _ in range(claims):
            started = time.perf_counter()
            try:
                jobs = await repository.claim_jobs(lanes=[LANE], limit=limit, owner=owner, lease_seconds=90)
            except Exception as exc:  # noqa: BLE001 - a deadlock or any failure is a result
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            timings.append((time.perf_counter() - started) * 1000)
            claimed.extend((job.id, job.attempt) for job in jobs)
            await _put_back(reset, [job.id for job in jobs], fences=fences)
            if think_max:
                await asyncio.sleep(random.uniform(0, think_max))
    finally:
        await reset.close()
        await pool.close()
    return {"timings": timings, "claimed": claimed, "errors": errors}


def _concurrent(dsn: str, *, claimers: int, limit: int, claims: int, think_max: float, fences: bool) -> dict:
    start_at = time.time() + 5.0
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                __file__,
                "claimer",
                "--dsn",
                dsn,
                "--owner",
                f"bench-claimer-{index}",
                "--limit",
                str(limit),
                "--claims",
                str(claims),
                "--think-max",
                str(think_max),
                "--start-at",
                str(start_at),
                "--fences",
                "enqueue" if fences else "none",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index in range(claimers)
    ]
    timings: list[float] = []
    claimed: list[tuple[str, int]] = []
    errors: list[str] = []
    for process in processes:
        out, err = process.communicate()
        if process.returncode != 0:
            last = err.strip().splitlines()[-1] if err.strip() else ""
            errors.append(f"claimer exited {process.returncode}: {last}")
            continue
        result = json.loads(out.strip().splitlines()[-1])
        timings.extend(result["timings"])
        claimed.extend(tuple(item) for item in result["claimed"])
        errors.extend(result["errors"])
    duplicates = len(claimed) - len(set(claimed))
    return {**_summary(timings), "claimed": len(claimed), "duplicates": duplicates, "errors": errors[:5]}


async def _server_version(dsn: str) -> str:
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetchval("SHOW server_version")
    finally:
        await conn.close()


def run(args: argparse.Namespace) -> dict:
    if args.migrate:
        asyncio.run(migrate(args.dsn))
    report: dict = {
        "postgres": asyncio.run(_server_version(args.dsn)),
        "partitions": args.partitions,
        "running": args.running,
        "history": args.history,
        "claimers": args.claimers,
        "fences": args.fences,
        "runs": [],
    }
    fences = args.fences == "enqueue"
    for size in [int(item) for item in args.sizes.split(",")]:
        asyncio.run(
            seed(
                args.dsn,
                queued=size,
                partitions=args.partitions,
                running=args.running,
                history=args.history,
                fences=fences,
            )
        )
        for limit in [int(item) for item in args.limits.split(",")]:
            single = asyncio.run(
                claim_loop(
                    args.dsn,
                    owner="bench-single",
                    limit=limit,
                    claims=args.single_claims,
                    think_max=0.0,
                    start_at=None,
                    warmup=20,
                    fences=fences,
                )
            )
            report["runs"].append(
                {
                    "queued": size,
                    "limit": limit,
                    "claimers": 1,
                    "think": "none",
                    **_summary(single["timings"]),
                    "claimed": len(single["claimed"]),
                    "duplicates": len(single["claimed"]) - len(set(single["claimed"])),
                    "errors": single["errors"][:5],
                    "target_ms": SINGLE_TARGET_MS,
                }
            )
            for think_max, label in ((0.0, "none"), (2.0, "0-2 s")):
                result = _concurrent(
                    args.dsn,
                    claimers=args.claimers,
                    limit=limit,
                    claims=args.concurrent_claims,
                    think_max=think_max,
                    fences=fences,
                )
                report["runs"].append(
                    {
                        "queued": size,
                        "limit": limit,
                        "claimers": args.claimers,
                        "think": label,
                        **result,
                        "target_ms": CONCURRENT_TARGET_MS,
                    }
                )
    # A run that claimed nothing timed empty claims: it measures nothing.
    for item in report["runs"]:
        item["meets_target"] = (
            item["p95_ms"] < item["target_ms"] and item["claimed"] > 0 and not item["duplicates"] and not item["errors"]
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode")
    full = sub.add_parser("run")
    full.add_argument("--dsn", required=True)
    full.add_argument("--sizes", default="10000,100000")
    full.add_argument("--limits", default="1,4")
    full.add_argument("--partitions", type=int, default=200)
    full.add_argument("--running", type=int, default=300)
    full.add_argument("--history", type=int, default=2000)
    full.add_argument("--claimers", type=int, default=50)
    full.add_argument("--single-claims", type=int, default=300)
    full.add_argument("--concurrent-claims", type=int, default=20)
    full.add_argument(
        "--fences",
        choices=("enqueue", "none"),
        default="enqueue",
        help="queued jobs hold their fence (enqueue) or have none",
    )
    full.add_argument("--out")
    full.add_argument("--migrate", action="store_true", help="create the database and run the migrations first")
    one = sub.add_parser("claimer")
    one.add_argument("--dsn", required=True)
    one.add_argument("--owner", required=True)
    one.add_argument("--limit", type=int, required=True)
    one.add_argument("--claims", type=int, required=True)
    one.add_argument("--think-max", type=float, default=0.0)
    one.add_argument("--start-at", type=float)
    one.add_argument(
        "--fences",
        choices=("enqueue", "none"),
        default="enqueue",
        help="queued jobs hold their fence (enqueue) or have none",
    )
    args = parser.parse_args(
        sys.argv[1:] if len(sys.argv) > 1 and sys.argv[1] in {"run", "claimer"} else ["run", *sys.argv[1:]]
    )
    if args.mode == "claimer":
        result = asyncio.run(
            claim_loop(
                args.dsn,
                owner=args.owner,
                limit=args.limit,
                claims=args.claims,
                think_max=args.think_max,
                start_at=args.start_at,
                fences=args.fences == "enqueue",
            )
        )
        print(json.dumps(result))
        return
    report = run(args)
    text = json.dumps(report, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    os.environ.setdefault("ALLOW_INSECURE_SECRETS", "true")
    main()
