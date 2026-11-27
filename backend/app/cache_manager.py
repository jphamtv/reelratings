"""
This module manages the caching of trending movies data using a scheduler.
It periodically updates the cache to ensure fresh data is available.
"""
import logging
import redis
import redis.exceptions
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from app.redis_client import set_key, ensure_connection, redis_client, keepalive
from app.tmdb_api import fetch_trending_movies
from app.imdb_ratings import refresh_imdb_ratings
from app.utils.healthchecks import ping_healthcheck
from environs import Env
from redis.exceptions import LockError

logger = logging.getLogger(__name__)

# redis_client = redis.from_url(env.str("REDIS_URL"), decode_responses=True)

env = Env()
env.read_env()

TMDB_API_KEY = env.str("TMDB_API_KEY")

"""
Fetches trending movies from TMDB API and updates the Redis cache.
Logs success or failure of the operation.
"""


async def update_trending_movies_cache():
    ensure_connection()

    # Redis lock used to prevent multiple workers processing trending movies update
    lock = redis_client.lock(
        "trending_movies_update_lock", timeout=600
    )  # 10 minutes timeout, matching uvicorn workers timeout

    try:
        have_lock = lock.acquire(blocking=False)
        if have_lock:
            logging.info("Acquired lock for trending movies update")
            try:
                movies = await fetch_trending_movies(TMDB_API_KEY)
                if not movies:
                    raise ValueError("TMDB returned no trending movies")
                set_key("trending_movies", movies)
                logging.info("Trending movies cache updated successfully")
                await ping_healthcheck("trending-refresh")
            except Exception as e:
                logging.error(
                    f"Error updating trending movies cache: {type(e).__name__}: {str(e)}."
                )
            finally:
                lock.release()
                logging.info("Released lock for trending movies update")
        else:
            logging.info("Update already in progress, skipping this run")
    except LockError as e:
        logging.error(f"Error acquiring lock: {type(e).__name__}: {str(e)}.")
    except redis.exceptions.ConnectionError as e:
        logging.error(f"Redis connection error: {type(e).__name__}: {str(e)}.")


"""
Writes a keepalive key to Redis so the free Redis Cloud database is not deleted
for inactivity. Runs on its own schedule, independent of trending/API traffic.
"""


async def run_redis_keepalive():
    if keepalive():
        await ping_healthcheck("redis-keepalive")


"""
Initializes and starts the AsyncIOScheduler to periodically update the trending movies cache.
Returns the initialized scheduler object.
"""


def start_scheduler():
    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        update_trending_movies_cache,
        trigger=CronTrigger(hour=3, minute=0),  # Run daily at 3AM
        id="update_trending_movies_cache",
        name="Update trending movies cache",
        replace_existing=True,
    )
    # Hourly check; refresh_imdb_ratings only downloads once the file is ~20h
    # old (about once a day), so a failed download is retried the next hour.
    scheduler.add_job(
        refresh_imdb_ratings,
        trigger=CronTrigger(minute=30),  # Every hour at :30
        id="refresh_imdb_ratings",
        name="Refresh IMDb ratings dataset",
        replace_existing=True,
    )
    # Weekly keepalive write so a quiet week can't trip Redis Cloud's ~14-day
    # free-tier inactivity deletion (KB 34131767970450).
    scheduler.add_job(
        run_redis_keepalive,
        trigger=CronTrigger(day_of_week="mon", hour=4, minute=0),  # Mondays at 4AM
        id="redis_keepalive",
        name="Redis keepalive (prevent free-tier inactivity deletion)",
        replace_existing=True,
    )
    logger.info(
        "Scheduler started: IMDb ratings check hourly at :30, trending refresh daily at 3:00 AM, Redis keepalive weekly on Mondays at 4:00 AM"
    )
    scheduler.start()
    return scheduler
