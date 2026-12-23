import pytest
import redis
from fastapi.testclient import TestClient
from httpx import AsyncClient
from unittest.mock import patch
from app import main
from app.main import app

client = TestClient(app)


def test_trending_movies():
    response = client.get("/api/trending")
    assert response.status_code == 200
    assert "results" in response.json()


def test_search():
    response = client.get("/api/search?query=Inception")
    assert response.status_code == 200
    assert "results" in response.json()


@pytest.mark.asyncio
async def test_title_details():
    async with AsyncClient(app=app, base_url="http://test") as ac:
        response = await ac.get("/api/details/27205/movie")
    assert response.status_code == 200
    data = response.json()
    assert "tmdb_data" in data
    assert "external_data" in data


def test_director_movies():
    response = client.get("/api/director/138")
    assert response.status_code == 200
    assert "results" in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [redis.exceptions.ConnectionError, redis.exceptions.TimeoutError]
)
async def test_title_details_without_redis(monkeypatch, error):
    def redis_down(*args, **kwargs):
        raise error("Redis is down")

    async def fake_tmdb(*args):
        return {
            "imdb_id": "tt1375666",
            "title": "Inception",
            "year": "2010",
            "justwatch_url": None,
        }

    async def fake_external(*args):
        return {"imdb_rating": 8.8}

    monkeypatch.setattr(main, "get_key", redis_down)
    monkeypatch.setattr(main, "set_key", redis_down)
    monkeypatch.setattr(main, "fetch_title_details", fake_tmdb)
    monkeypatch.setattr(main, "get_movie_data", fake_external)

    data = await main.title_details("27205", "movie")

    assert data["tmdb_data"]["title"] == "Inception"
    assert data["external_data"]["imdb_rating"] == 8.8
