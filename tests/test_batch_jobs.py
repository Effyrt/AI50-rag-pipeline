"""Scraper and extractor job entry points. No browser, no GCS, no OpenAI."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.backend import extractor_gcp, scraper_gcp
from src.backend.raw_store import LocalStore, run_manifest_path

SEED = [
    {"company_id": f"id-{i}", "company_name": f"Co{i}", "website": f"https://co{i}.example"}
    for i in range(10)
]


class TestRunConfig:
    def test_defaults_to_full_with_every_page(self):
        cfg = scraper_gcp.resolve_run_config({})
        assert cfg["run_mode"] == "full"
        assert cfg["pages"] == scraper_gcp.ALL_PAGES
        assert cfg["run_id"].startswith("full_")

    def test_daily_honours_dag_env(self):
        """The daily DAG passes these three; they used to be ignored entirely."""
        cfg = scraper_gcp.resolve_run_config(
            {"RUN_MODE": "daily", "RUN_ID": "daily_2026-11-28", "PAGES": "about,careers,blog"}
        )
        assert cfg == {
            "run_mode": "daily",
            "run_id": "daily_2026-11-28",
            "pages": ["about", "careers", "blog"],
        }

    def test_daily_defaults_to_key_pages(self):
        assert scraper_gcp.resolve_run_config({"RUN_MODE": "daily"})["pages"] == ["about", "careers", "blog"]

    def test_unknown_page_rejected(self):
        with pytest.raises(ValueError, match="Unknown page"):
            scraper_gcp.resolve_run_config({"PAGES": "about,investors"})

    def test_run_id_cannot_escape_the_runs_folder(self):
        with pytest.raises(ValueError):
            scraper_gcp.resolve_run_config({"RUN_ID": "../../other-company"})


class TestCompanySelection:
    def test_all_companies_by_default(self):
        assert len(scraper_gcp.select_companies(SEED, {})) == 10

    def test_explicit_ids(self):
        picked = scraper_gcp.select_companies(SEED, {"COMPANY_IDS": "id-3, id-7"})
        assert [c["company_id"] for c in picked] == ["id-3", "id-7"]

    @pytest.mark.parametrize("tasks", [3, 4, 50])
    def test_parallel_tasks_split_companies_evenly(self, tasks):
        """Every company exactly once, spread evenly across tasks.

        Contiguous slicing (len // tasks per task, remainder to the last) put all 10
        companies on the last of 50 tasks, and 4 of 10 on the last of 3 - that task
        alone then ran into the job's task timeout.
        """
        per_task = []
        for index in range(tasks):
            env = {"CLOUD_RUN_TASK_INDEX": str(index), "CLOUD_RUN_TASK_COUNT": str(tasks)}
            per_task.append([c["company_id"] for c in scraper_gcp.select_companies(SEED, env)])
        assert sorted(sum(per_task, [])) == sorted(c["company_id"] for c in SEED)
        assert max(map(len, per_task)) - min(map(len, per_task)) <= 1


class FakeScraper:
    """Stands in for PlaywrightScraper: writes the given page texts."""

    def __init__(self, pages: dict[str, str], calls: list):
        self.pages, self.calls = pages, calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def scrape_company(self, company_id, company_name, website, output_dir, forbes_data,
                       page_types=None, preferred_urls=None):
        self.calls.append({"page_types": page_types, "preferred_urls": preferred_urls})
        out = Path(output_dir) / company_id
        out.mkdir(parents=True, exist_ok=True)
        success = {}
        for page in page_types:
            if page in self.pages:
                (out / f"{page}.txt").write_text(self.pages[page])
                (out / f"{page}.html").write_text(f"<p>{self.pages[page]}</p>")
                success[page] = f"{website}/found/{page}"
        return {"pages_scraped": len(success), "success": success}


class TestScrapeOneEndToEnd:
    def test_full_then_daily_run_skips_unchanged(self, tmp_path):
        store = LocalStore(tmp_path / "raw")
        company = SEED[0]
        calls: list = []
        pages = {p: f"{p} content " * 80 for p in scraper_gcp.ALL_PAGES}

        full = scraper_gcp.scrape_one(
            company, scraper_gcp.resolve_run_config({"RUN_ID": "full_2025-11-07"}), store, SEED,
            scraper_factory=lambda: FakeScraper(pages, calls), work_dir_root=tmp_path / "work",
        )
        assert len(full["changed"]) == 10

        daily_cfg = scraper_gcp.resolve_run_config({"RUN_MODE": "daily", "RUN_ID": "daily_2025-11-08"})
        daily = scraper_gcp.scrape_one(
            company, daily_cfg, store, SEED,
            scraper_factory=lambda: FakeScraper(pages, calls), work_dir_root=tmp_path / "work",
        )
        assert daily["changed"] == []
        assert sorted(daily["unchanged"]) == ["about", "blog", "careers"]
        # The daily run asked only for the key pages, at the URLs found last time.
        assert calls[1]["page_types"] == ["about", "careers", "blog"]
        assert calls[1]["preferred_urls"]["careers"] == "https://co0.example/found/careers"

    def test_scraper_crash_is_recorded_not_raised(self, tmp_path):
        class Boom:
            def __enter__(self):
                raise RuntimeError("browser failed to launch")

            def __exit__(self, *exc):
                return False

        manifest = scraper_gcp.scrape_one(
            SEED[1], scraper_gcp.resolve_run_config({"RUN_MODE": "daily", "RUN_ID": "r1"}),
            LocalStore(tmp_path / "raw"), SEED, scraper_factory=Boom, work_dir_root=tmp_path / "work",
        )
        assert manifest["failed"] == ["about", "careers", "blog"]
        assert (tmp_path / "raw" / "id-1" / "runs" / "r1" / "run_manifest.json").exists()


class FakeBlob:
    def __init__(self, data: dict, name: str):
        self.data, self.name = data, name

    def exists(self):
        return self.name in self.data

    def download_as_text(self):
        return self.data[self.name]


class FakeBucket:
    def __init__(self, data: dict):
        self.data = data

    def blob(self, name):
        return FakeBlob(self.data, name)


class TestExtractorSkipsUnchanged:
    def manifest(self, changed):
        return json.dumps({"changed": changed, "unchanged": [], "failed": []})

    def test_no_run_id_extracts_everything(self):
        assert extractor_gcp.needs_extraction(FakeBucket({}), "id-0", None)[0] is True

    def test_changed_company_is_extracted(self):
        bucket = FakeBucket({run_manifest_path("id-0", "daily_x"): self.manifest(["careers"])})
        go, reason = extractor_gcp.needs_extraction(bucket, "id-0", "daily_x")
        assert go and "careers" in reason

    def test_unchanged_company_is_skipped(self):
        bucket = FakeBucket({run_manifest_path("id-0", "daily_x"): self.manifest([])})
        assert extractor_gcp.needs_extraction(bucket, "id-0", "daily_x")[0] is False

    def test_company_missing_from_run_is_skipped(self):
        assert extractor_gcp.needs_extraction(FakeBucket({}), "id-0", "daily_x")[0] is False

    def test_seed_is_read_from_the_image_not_the_bucket(self):
        """The bucket copy was never uploaded; the image always ships the seed."""
        class Unreachable:
            def blob(self, name):
                raise AssertionError("must not touch the bucket when the seed is local")

        assert len(extractor_gcp.load_seed(Unreachable())) == 50
