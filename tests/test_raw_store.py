"""Delta publishing of scraped pages (Lab 3, roadmap T-4.6). Runs against local disk."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.backend.raw_store import (
    LocalStore,
    is_current_object,
    is_current_page_text,
    load_metadata,
    previous_page_urls,
    publish_scrape,
    text_hash,
)

COMPANY = {
    "company_id": "cb8d08ba-1dbb-4078-90bc-7a4fa3161905",
    "company_name": "Abridge",
    "website": "https://abridge.com",
}
CID = COMPANY["company_id"]


def write_scrape(dir_: Path, pages: dict[str, str]) -> dict:
    """Simulate PlaywrightScraper output for the given page texts."""
    dir_.mkdir(parents=True, exist_ok=True)
    for page, text in pages.items():
        (dir_ / f"{page}.txt").write_text(text)
        (dir_ / f"{page}.html").write_text(f"<html nonce='{hash(text)}'>{text}</html>")
    return {"success": {p: f"https://abridge.com/{p}" for p in pages}}


@pytest.fixture
def store(tmp_path):
    return LocalStore(tmp_path / "raw")


def test_full_run_publishes_every_page(store, tmp_path):
    pages = {"homepage": "Home " * 200, "about": "About " * 200}
    result = write_scrape(tmp_path / "s1", pages)
    manifest = publish_scrape(store, COMPANY, tmp_path / "s1", result, "full_2025-11-07", "full", pages)

    assert sorted(manifest["changed"]) == ["about", "homepage"]
    assert manifest["unchanged"] == [] and manifest["failed"] == []
    root = tmp_path / "raw" / CID
    assert (root / "about.txt").exists() and (root / "about.html").exists()
    assert (root / "runs" / "full_2025-11-07" / "about.txt").exists()
    assert (root / "runs" / "full_2025-11-07" / "run_manifest.json").exists()


def test_second_daily_run_skips_unchanged_pages(store, tmp_path):
    """The T-4.6 acceptance criterion: a repeat run measurably skips unchanged pages."""
    pages = {"about": "About us " * 100, "careers": "Jobs " * 100, "blog": "Post " * 100}
    publish_scrape(store, COMPANY, tmp_path / "s1", write_scrape(tmp_path / "s1", pages),
                   "full_2025-11-07", "full", pages)

    # Next day: only careers changed. HTML differs on every page (nonce), text does not.
    pages2 = dict(pages, careers="Jobs " * 100 + "New role: ML engineer")
    manifest = publish_scrape(store, COMPANY, tmp_path / "s2", write_scrape(tmp_path / "s2", pages2),
                              "daily_2025-11-08", "daily", ["about", "careers", "blog"])

    assert manifest["changed"] == ["careers"]
    assert sorted(manifest["unchanged"]) == ["about", "blog"]
    run_dir = tmp_path / "raw" / CID / "runs" / "daily_2025-11-08"
    assert (run_dir / "careers.txt").exists()
    assert not (run_dir / "about.txt").exists(), "unchanged pages must not be re-uploaded"
    assert "ML engineer" in (tmp_path / "raw" / CID / "careers.txt").read_text()


def test_whitespace_only_change_is_unchanged(store, tmp_path):
    pages = {"about": "About   us\n\nwe build"}
    publish_scrape(store, COMPANY, tmp_path / "s1", write_scrape(tmp_path / "s1", pages), "r1", "full", pages)
    manifest = publish_scrape(store, COMPANY, tmp_path / "s2",
                              write_scrape(tmp_path / "s2", {"about": "About us we build "}),
                              "r2", "daily", ["about"])
    assert manifest["unchanged"] == ["about"]


def test_failed_page_is_recorded_and_previous_version_kept(store, tmp_path):
    pages = {"about": "About " * 100, "blog": "Blog " * 100}
    publish_scrape(store, COMPANY, tmp_path / "s1", write_scrape(tmp_path / "s1", pages), "r1", "full", pages)

    result = write_scrape(tmp_path / "s2", {"about": "About " * 100})  # blog fetch failed
    manifest = publish_scrape(store, COMPANY, tmp_path / "s2", result, "r2", "daily", ["about", "blog"])

    assert manifest["failed"] == ["blog"]
    assert (tmp_path / "raw" / CID / "blog.txt").exists()
    page_types = {p["page_type"] for p in load_metadata(store, CID)["pages_scraped"]}
    assert page_types == {"about", "blog"}


def test_manifest_written_even_when_every_page_fails(store, tmp_path):
    """So the DAG can distinguish 'attempted and failed' from 'never ran'."""
    (tmp_path / "s1").mkdir()
    manifest = publish_scrape(store, COMPANY, tmp_path / "s1", {"success": {}}, "r1", "daily", ["about"])
    assert manifest["failed"] == ["about"]
    assert json.loads(store.read_text(f"{CID}/runs/r1/run_manifest.json"))["failed"] == ["about"]


def test_metadata_has_the_shape_the_extractor_reads(store, tmp_path):
    """extractor_v4_bi reads pages_scraped as a list of {page_type, source_url, crawled_at}.

    The scraper used to write an integer there, so provenance URLs were always empty.
    """
    pages = {"about": "About " * 100}
    publish_scrape(store, COMPANY, tmp_path / "s1", write_scrape(tmp_path / "s1", pages),
                   "r1", "full", pages, crawled_at="2025-11-07T03:00:00Z")
    meta = load_metadata(store, CID)
    assert meta["company_name"] == "Abridge"
    assert meta["source_url"] == "https://abridge.com"  # Lab 1 metadata fields
    assert meta["crawled_at"] == "2025-11-07T03:00:00Z"
    (page,) = meta["pages_scraped"]
    assert page["page_type"] == "about"
    assert page["source_url"] == "https://abridge.com/about"
    assert page["crawled_at"] == "2025-11-07T03:00:00Z"


def test_previous_urls_feed_the_next_run(store, tmp_path):
    pages = {"careers": "Jobs " * 100}
    publish_scrape(store, COMPANY, tmp_path / "s1", write_scrape(tmp_path / "s1", pages), "r1", "full", pages)
    assert previous_page_urls(load_metadata(store, CID)) == {"careers": "https://abridge.com/careers"}


def test_text_hash_ignores_whitespace_but_not_content():
    assert text_hash("a  b\nc") == text_hash("a b c")
    assert text_hash("a b c") != text_hash("a b d")


@pytest.mark.parametrize(
    "name, expected",
    [
        (f"{CID}/about.txt", True),
        (f"{CID}/metadata.json", True),
        (f"{CID}/runs/daily_2025-11-08/about.txt", False),
        ("other-id/about.txt", False),
    ],
)
def test_is_current_object(name, expected):
    assert is_current_object(name, CID) is expected


@pytest.mark.parametrize(
    "name, expected",
    [
        (f"{CID}/about.txt", True),
        (f"{CID}/about.html", False),
        (f"{CID}/metadata.json", False),
        (f"{CID}/runs/daily_2025-11-08/about.txt", False),
        ("vector_index/notes.txt", False),
        ("forbes_ai50_seed.json", False),
    ],
)
def test_rag_builder_reads_only_current_page_text(name, expected):
    assert is_current_page_text(name) is expected
