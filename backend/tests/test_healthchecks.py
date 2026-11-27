import pytest

from app.utils import healthchecks


@pytest.mark.asyncio
async def test_ping_skipped_without_key(monkeypatch):
    monkeypatch.setattr(healthchecks, "PING_KEY", "")
    assert await healthchecks.ping_healthcheck("imdb-ratings") is False


@pytest.mark.asyncio
async def test_ping_failure_never_raises(monkeypatch):
    monkeypatch.setattr(healthchecks, "PING_KEY", "test-key")
    monkeypatch.setattr(healthchecks, "PING_BASE_URL", "http://127.0.0.1:9")
    assert await healthchecks.ping_healthcheck("imdb-ratings") is False
