"""
Success pings to Healthchecks.io for scheduled jobs.

Each job pings https://hc-ping.com/<ping key>/<slug> when it succeeds. The
check on Healthchecks.io is configured with an expected period, and emails if
no ping arrives in time, which catches failures that never raise an error
(scheduler not running, container down) as well as ones that do.

Set HEALTHCHECKS_PING_KEY (Project settings -> Ping key) to enable. Without
it, pings are skipped, so local development needs no setup.
"""
import logging

import httpx
from environs import Env

logger = logging.getLogger(__name__)

env = Env()
env.read_env()

PING_KEY = env.str("HEALTHCHECKS_PING_KEY", "")
PING_BASE_URL = "https://hc-ping.com"


async def ping_healthcheck(slug):
    """Report a successful run. Never raises: monitoring must not break jobs."""
    if not PING_KEY:
        return False
    url = f"{PING_BASE_URL}/{PING_KEY}/{slug}"
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(url)
                response.raise_for_status()
            return True
        except Exception as exc:
            # Don't log the URL: it contains the ping key.
            logger.warning(
                f"Healthchecks ping for {slug} failed (attempt {attempt + 1}/2): "
                f"{type(exc).__name__}"
            )
    return False
