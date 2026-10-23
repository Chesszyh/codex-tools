"""Keep recent measurements and aggregate expired records before removing them."""
import csv
import gzip
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

RAW_DAYS = 3
MAINTENANCE_SECONDS = 300


def cutoff_stamp(now: float) -> str:
    return datetime.fromtimestamp(now - RAW_DAYS * 86400, timezone.utc).isoformat(timespec="microseconds")


def prepare(con: sqlite3.Connection) -> None:
    con.executescript("""
        CREATE INDEX IF NOT EXISTS observations_time ON observations(observed_at);
        CREATE INDEX IF NOT EXISTS requests_time ON requests(finished_at);
        CREATE TABLE IF NOT EXISTS request_daily (
            day TEXT, model TEXT, effort TEXT, request_count INTEGER,
            duration_seconds REAL, output_tokens INTEGER, reasoning_tokens INTEGER,
            input_tokens INTEGER, cached_input_tokens INTEGER,
            min_request_tps REAL, max_request_tps REAL,
            PRIMARY KEY(day,model,effort));
        CREATE TABLE IF NOT EXISTS observation_daily (
            day TEXT, status TEXT, sample_count INTEGER, elapsed_count INTEGER,
            elapsed_sum REAL, max_elapsed_seconds REAL, PRIMARY KEY(day,status));
    """)


def export_gzip(con: sqlite3.Connection, directory: Path, table: str) -> None:
    path = directory / (table + ".csv.gz")
    temporary = path.with_suffix(".gz.tmp")
    try:
        cursor = con.execute(f"SELECT * FROM {table}")
        with gzip.open(temporary, "wt", encoding="utf-8", newline="", compresslevel=6) as stream:
            writer = csv.writer(stream)
            writer.writerow([column[0] for column in cursor.description])
            writer.writerows(cursor)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def maintain(con: sqlite3.Connection, directory: Path, now: float) -> dict:
    cutoff = cutoff_stamp(now)
    # Aggregation and deletion must commit together so retries cannot double-count history.
    with con:
        con.execute("""INSERT INTO request_daily
            SELECT substr(finished_at,1,10), model, effort, count(*), sum(duration_seconds),
                   sum(output_tokens), sum(reasoning_tokens), sum(input_tokens),
                   sum(cached_input_tokens), min(request_tps), max(request_tps)
            FROM requests WHERE finished_at < ? GROUP BY 1,2,3
            ON CONFLICT(day,model,effort) DO UPDATE SET
                request_count=request_count+excluded.request_count,
                duration_seconds=duration_seconds+excluded.duration_seconds,
                output_tokens=output_tokens+excluded.output_tokens,
                reasoning_tokens=reasoning_tokens+excluded.reasoning_tokens,
                input_tokens=input_tokens+excluded.input_tokens,
                cached_input_tokens=cached_input_tokens+excluded.cached_input_tokens,
                min_request_tps=min(min_request_tps,excluded.min_request_tps),
                max_request_tps=max(max_request_tps,excluded.max_request_tps)""", (cutoff,))
        con.execute("""INSERT INTO observation_daily
            SELECT substr(observed_at,1,10), status, count(*), count(elapsed_seconds),
                   coalesce(sum(elapsed_seconds),0), max(elapsed_seconds)
            FROM observations WHERE observed_at < ? GROUP BY 1,2
            ON CONFLICT(day,status) DO UPDATE SET
                sample_count=sample_count+excluded.sample_count,
                elapsed_count=elapsed_count+excluded.elapsed_count,
                elapsed_sum=elapsed_sum+excluded.elapsed_sum,
                max_elapsed_seconds=CASE
                    WHEN max_elapsed_seconds IS NULL THEN excluded.max_elapsed_seconds
                    WHEN excluded.max_elapsed_seconds IS NULL THEN max_elapsed_seconds
                    ELSE max(max_elapsed_seconds,excluded.max_elapsed_seconds) END""", (cutoff,))
        requests = con.execute("DELETE FROM requests WHERE finished_at < ?", (cutoff,)).rowcount
        observations = con.execute("DELETE FROM observations WHERE observed_at < ?", (cutoff,)).rowcount
    pages = con.execute("PRAGMA page_count").fetchone()[0]
    free = con.execute("PRAGMA freelist_count").fetchone()[0]
    page_size = con.execute("PRAGMA page_size").fetchone()[0]
    if free * page_size >= 64 * 1024**2 and free >= pages / 10:
        con.execute("VACUUM")
    for table in ("observations", "request_daily", "observation_daily"):
        export_gzip(con, directory, table)
    (directory / "observations.csv").unlink(missing_ok=True)
    return dict(cutoff=cutoff, requests_removed=requests, observations_removed=observations)
