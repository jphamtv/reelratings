"""
IMDb ratings from IMDb's official daily dataset (title.ratings.tsv.gz).

OMDb's copy of IMDb ratings lags badly for new releases: recent titles with
tens of thousands of IMDb votes come back as "N/A". IMDb publishes the ratings
for every title once a day at https://datasets.imdbws.com/ (personal and
non-commercial use, see https://developer.imdb.com/non-commercial-datasets/).

The file has ~1.7M rows, too many for the free Redis Cloud tier, so it is
loaded into a local read-only SQLite file (~30MB on disk, almost no RAM).
Refreshes build a new file next to the old one and swap it in atomically, so
lookups never see a half-written database. A failed or truncated download
leaves the previous file in place and is retried; each success pings
Healthchecks.io so a run of failures (hidden by the OMDb fallback) alerts.
"""
import asyncio
import csv
import fcntl
import gzip
import json
import logging
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timezone

import httpx
from environs import Env

from app.utils.healthchecks import ping_healthcheck

logger = logging.getLogger(__name__)

env = Env()
env.read_env()

DATASET_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
DATA_DIR = env.str("IMDB_DATA_DIR", os.path.join(tempfile.gettempdir(), "reelratings"))
DB_PATH = os.path.join(DATA_DIR, "imdb_ratings.sqlite")
LOCK_PATH = os.path.join(DATA_DIR, "imdb_ratings.lock")

STATUS_PATH = os.path.join(DATA_DIR, "imdb_ratings_status.json")
HEALTHCHECK_SLUG = "imdb-ratings"

# IMDb regenerates the file daily. The scheduler checks hourly and downloads
# once the file is older than this, so a normal day has one download and a
# failed one is retried within the hour.
MAX_AGE_SECONDS = 20 * 60 * 60
# Reported as stale by the status endpoint past this age.
STALE_AFTER_SECONDS = 26 * 60 * 60
# Waits between attempts within one check (3 attempts in total).
RETRY_DELAYS_SECONDS = (30, 120)
# Sanity floor: the real file has ~1.7M rows. Fewer means a bad download.
MIN_EXPECTED_ROWS = 1_000_000
DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, read=120.0)


def _db_age_seconds():
    try:
        return time.time() - os.path.getmtime(DB_PATH)
    except FileNotFoundError:
        return None


def _build_db(gz_path, db_path):
    """Load the gzipped TSV into a new SQLite file. Returns the row count."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute(
            "CREATE TABLE ratings ("
            " id INTEGER PRIMARY KEY,"  # tconst without the "tt" prefix
            " rating TEXT NOT NULL,"
            " votes INTEGER NOT NULL)"
        )
        with gzip.open(gz_path, "rt", encoding="utf-8", newline="") as f:
            reader = csv.reader(f, delimiter="\t", quoting=csv.QUOTE_NONE)
            header = next(reader)
            if header[:3] != ["tconst", "averageRating", "numVotes"]:
                raise ValueError(f"Unexpected IMDb dataset header: {header}")
            rows = (
                (int(tconst[2:]), rating, int(votes))
                for tconst, rating, votes in reader
                if tconst.startswith("tt")
            )
            conn.executemany("INSERT INTO ratings VALUES (?, ?, ?)", rows)
        conn.commit()
        return conn.execute("SELECT COUNT(*) FROM ratings").fetchone()[0]
    finally:
        conn.close()


async def _download(gz_path):
    async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT) as client:
        async with client.stream("GET", DATASET_URL) as response:
            response.raise_for_status()
            with open(gz_path, "wb") as f:
                async for chunk in response.aiter_bytes(1 << 16):
                    f.write(chunk)


def _remove_files(*paths):
    for path in paths:
        if os.path.exists(path):
            os.remove(path)


async def _refresh_once():
    """Download, build and swap in a new database. Raises on any failure and
    leaves the current database untouched. Returns the number of titles."""
    gz_tmp = os.path.join(DATA_DIR, "title.ratings.tsv.gz.part")
    db_tmp = DB_PATH + ".part"
    try:
        _remove_files(gz_tmp, db_tmp)
        await _download(gz_tmp)
        count = await asyncio.to_thread(_build_db, gz_tmp, db_tmp)
        if count < MIN_EXPECTED_ROWS:
            raise ValueError(f"IMDb dataset only had {count} rows")
        os.replace(db_tmp, DB_PATH)
        return count
    finally:
        _remove_files(gz_tmp, db_tmp)


def _write_status(**fields):
    """Persist refresh status next to the database so every worker (and the
    status endpoint) sees the same thing."""
    status = _read_status()
    status.update(fields)
    tmp = STATUS_PATH + ".part"
    with open(tmp, "w") as f:
        json.dump(status, f)
    os.replace(tmp, STATUS_PATH)


def _read_status():
    try:
        with open(STATUS_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


async def refresh_imdb_ratings(max_age_seconds=MAX_AGE_SECONDS):
    """Download the dataset and swap in a new database if the current one is
    missing or older than max_age_seconds. Retries a failed download a few
    times before giving up until the next scheduled check.

    Safe to call from every worker: a file lock makes sure only one process
    does the work. Pings Healthchecks.io after each successful download.

    :return: True if a new database was installed, else False.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    age = _db_age_seconds()
    if age is not None and age < max_age_seconds:
        return False

    lock_file = open(LOCK_PATH, "w")
    try:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("IMDb ratings refresh already running in another worker")
            return False

        # Another worker may have finished while we waited for the lock.
        age = _db_age_seconds()
        if age is not None and age < max_age_seconds:
            return False

        attempts = len(RETRY_DELAYS_SECONDS) + 1
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                count = await _refresh_once()
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                _write_status(last_error=error, last_error_at=_now_iso())
                if attempt < attempts:
                    delay = RETRY_DELAYS_SECONDS[attempt - 1]
                    logger.warning(
                        f"IMDb ratings refresh attempt {attempt}/{attempts} "
                        f"failed ({error}), retrying in {delay}s"
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error(
                    f"IMDb ratings refresh failed after {attempts} attempts, "
                    f"keeping previous data: {error}"
                )
                return False

            _write_status(titles=count, last_success_at=_now_iso())
            logger.info(
                "IMDb ratings refreshed: %d titles in %.1fs",
                count,
                time.monotonic() - started,
            )
            await ping_healthcheck(HEALTHCHECK_SLUG)
            return True
    finally:
        lock_file.close()


def get_imdb_ratings_status():
    """Summary for the status endpoint."""
    age = _db_age_seconds()
    status = _read_status()
    return {
        "loaded": age is not None,
        "age_hours": round(age / 3600, 1) if age is not None else None,
        "stale": age is None or age > STALE_AFTER_SECONDS,
        "titles": status.get("titles"),
        "last_success_at": status.get("last_success_at"),
        "last_error": status.get("last_error"),
        "last_error_at": status.get("last_error_at"),
    }


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def lookup_imdb_rating(imdb_id):
    """Return {"rating": "8.4", "votes": 809192} for an IMDb ID, or None if the
    title has no rating or the dataset hasn't been loaded yet."""
    if not imdb_id or not imdb_id.startswith("tt") or not imdb_id[2:].isdigit():
        return None
    try:
        # A fresh read-only connection per lookup picks up swapped-in files
        # and costs microseconds for a primary-key read.
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    except sqlite3.OperationalError:
        return None  # not downloaded yet
    try:
        row = conn.execute(
            "SELECT rating, votes FROM ratings WHERE id = ?", (int(imdb_id[2:]),)
        ).fetchone()
    except sqlite3.Error as exc:
        logger.error(f"IMDb ratings lookup failed: {type(exc).__name__}: {exc}")
        return None
    finally:
        conn.close()
    return {"rating": row[0], "votes": row[1]} if row else None
