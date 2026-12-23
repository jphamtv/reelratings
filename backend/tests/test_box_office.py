import pytest
from bs4 import BeautifulSoup

from app import main
from app.data_collection import _parse_box_office_amounts


def _total(label, value):
    return (
        '<div class="mojo-hero-total">'
        f'<span class="mojo-hero-total-label">{label}</span>'
        f'<span class="money mojo-hero-total-value">{value}</span></div>'
    )


def _page(*totals):
    return BeautifulSoup(
        f'<div class="mojo-hero-totals">{"".join(totals)}</div>', "html.parser"
    )


def test_parses_totals_by_label_not_position():
    soup = _page(
        _total("Worldwide (all releases)", "$270,072,492"),
        _total(
            '<span class="mojo-hero-totals-swatch"></span> Domestic '
            '(<span class="percent">56.1%</span>)',
            "$151,572,492",
        ),
        _total("International (43.9%)", "$118,500,000"),
    )
    assert _parse_box_office_amounts(soup) == [
        "$151,572,492",
        "$118,500,000",
        "$270,072,492",
    ]


def test_missing_figure_is_a_dash():
    soup = _page(
        _total("Worldwide", "$5,000,000"), _total("Domestic (100%)", "$5,000,000")
    )
    assert _parse_box_office_amounts(soup) == ["$5,000,000", "–", "$5,000,000"]


def test_page_without_totals_returns_none():
    assert _parse_box_office_amounts(_page()) is None


@pytest.mark.asyncio
async def test_repairs_entry_cached_while_scraper_was_broken(monkeypatch):
    saved = {}

    async def fake_amounts(imdb_id):
        assert imdb_id == "tt0111161"
        return ["$1", "$2", "$3"]

    monkeypatch.setattr(main, "get_box_office_amounts", fake_amounts)
    monkeypatch.setattr(main, "set_key", lambda key, value: saved.update({key: value}))

    data = {
        "tmdb_data": {"imdb_id": "tt0111161"},
        "external_data": {"box_office_amounts": []},
    }
    await main._repair_cached_box_office("details_278_movie", data)
    assert data["external_data"]["box_office_amounts"] == ["$1", "$2", "$3"]
    assert saved == {"details_278_movie": data}


@pytest.mark.asyncio
async def test_leaves_good_entries_alone(monkeypatch):
    async def fail(imdb_id):
        raise AssertionError("should not re-fetch")

    monkeypatch.setattr(main, "get_box_office_amounts", fail)
    for amounts in (None, ["$1", "$2", "$3"]):
        data = {"tmdb_data": {}, "external_data": {"box_office_amounts": amounts}}
        await main._repair_cached_box_office("key", data)
        assert data["external_data"]["box_office_amounts"] == amounts
