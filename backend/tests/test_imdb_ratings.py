import gzip
import os

import pytest

from app import imdb_ratings


def _write_dataset(path, rows, header="tconst\taverageRating\tnumVotes"):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(header + "\n")
        for row in rows:
            f.write("\t".join(row) + "\n")


@pytest.fixture
def pings():
    return []


@pytest.fixture
def data_dir(tmp_path, monkeypatch, pings):
    monkeypatch.setattr(imdb_ratings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(imdb_ratings, "DB_PATH", str(tmp_path / "ratings.sqlite"))
    monkeypatch.setattr(imdb_ratings, "LOCK_PATH", str(tmp_path / "ratings.lock"))
    monkeypatch.setattr(
        imdb_ratings, "STATUS_PATH", str(tmp_path / "ratings_status.json")
    )
    monkeypatch.setattr(imdb_ratings, "MIN_EXPECTED_ROWS", 2)
    monkeypatch.setattr(imdb_ratings, "RETRY_DELAYS_SECONDS", (0, 0))
    async def fake_ping(slug):
        pings.append(slug)
        return True

    monkeypatch.setattr(imdb_ratings, "ping_healthcheck", fake_ping)
    return tmp_path


def _fake_download(rows, **kwargs):
    async def download(gz_path):
        _write_dataset(gz_path, rows, **kwargs)

    return download


def test_lookup_before_download_returns_none(data_dir):
    assert imdb_ratings.lookup_imdb_rating("tt0111161") is None


@pytest.mark.asyncio
async def test_refresh_and_lookup(data_dir, monkeypatch, pings):
    rows = [("tt0111161", "9.3", "3100000"), ("tt35538033", "7.4", "179321")]
    monkeypatch.setattr(imdb_ratings, "_download", _fake_download(rows))

    assert await imdb_ratings.refresh_imdb_ratings() is True
    assert imdb_ratings.lookup_imdb_rating("tt0111161") == {
        "rating": "9.3",
        "votes": 3100000,
    }
    assert imdb_ratings.lookup_imdb_rating("tt35538033")["rating"] == "7.4"
    assert imdb_ratings.lookup_imdb_rating("tt0000001") is None
    assert imdb_ratings.lookup_imdb_rating("") is None
    assert imdb_ratings.lookup_imdb_rating("nm0000001") is None
    # Leaves no temp files behind
    assert sorted(os.listdir(data_dir)) == [
        "ratings.lock",
        "ratings.sqlite",
        "ratings_status.json",
    ]
    assert pings == ["imdb-ratings"]


@pytest.mark.asyncio
async def test_fresh_db_is_not_redownloaded(data_dir, monkeypatch):
    rows = [("tt1", "5.0", "10"), ("tt2", "6.0", "20")]
    monkeypatch.setattr(imdb_ratings, "_download", _fake_download(rows))
    assert await imdb_ratings.refresh_imdb_ratings() is True
    assert await imdb_ratings.refresh_imdb_ratings() is False
    assert await imdb_ratings.refresh_imdb_ratings(max_age_seconds=0) is True


@pytest.mark.asyncio
async def test_bad_download_keeps_previous_data(data_dir, monkeypatch):
    good = [("tt1", "5.0", "10"), ("tt2", "6.0", "20")]
    monkeypatch.setattr(imdb_ratings, "_download", _fake_download(good))
    await imdb_ratings.refresh_imdb_ratings()

    # Truncated file (below the row-count floor)
    monkeypatch.setattr(
        imdb_ratings, "_download", _fake_download([("tt1", "1.0", "1")])
    )
    assert await imdb_ratings.refresh_imdb_ratings(max_age_seconds=0) is False
    assert imdb_ratings.lookup_imdb_rating("tt1")["rating"] == "5.0"

    # Format change
    monkeypatch.setattr(
        imdb_ratings, "_download", _fake_download(good, header="a\tb\tc")
    )
    assert await imdb_ratings.refresh_imdb_ratings(max_age_seconds=0) is False

    # Network failure
    async def failing_download(gz_path):
        raise OSError("connection reset")

    monkeypatch.setattr(imdb_ratings, "_download", failing_download)
    assert await imdb_ratings.refresh_imdb_ratings(max_age_seconds=0) is False
    assert imdb_ratings.lookup_imdb_rating("tt2")["rating"] == "6.0"


@pytest.mark.asyncio
async def test_retries_then_succeeds(data_dir, monkeypatch, pings):
    calls = []
    good = _fake_download([("tt1", "5.0", "10"), ("tt2", "6.0", "20")])

    async def flaky_download(gz_path):
        calls.append(1)
        if len(calls) < 3:
            raise OSError("connection reset")
        await good(gz_path)

    monkeypatch.setattr(imdb_ratings, "_download", flaky_download)
    assert await imdb_ratings.refresh_imdb_ratings() is True
    assert len(calls) == 3
    assert pings == ["imdb-ratings"]

    status = imdb_ratings.get_imdb_ratings_status()
    assert status["loaded"] and not status["stale"]
    assert status["titles"] == 2
    assert status["last_success_at"]


@pytest.mark.asyncio
async def test_gives_up_after_three_attempts_without_ping(data_dir, monkeypatch, pings):
    calls = []

    async def failing_download(gz_path):
        calls.append(1)
        raise OSError("connection reset")

    monkeypatch.setattr(imdb_ratings, "_download", failing_download)
    assert await imdb_ratings.refresh_imdb_ratings() is False
    assert len(calls) == 3
    assert pings == []

    status = imdb_ratings.get_imdb_ratings_status()
    assert not status["loaded"] and status["stale"]
    assert status["last_error"] == "OSError: connection reset"
