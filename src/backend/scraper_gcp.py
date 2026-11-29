"""
Scraper job entry point (Cloud Run Job `ai50-scraper`; also runs locally).

Environment:
    RUN_MODE        "full" (default) scrapes every page type and publishes all of them;
                    "daily" scrapes PAGES only and publishes only pages whose content
                    changed since the last run (Lab 3, roadmap T-4.6).
    RUN_ID          names this run's subfolder: <company_id>/runs/<RUN_ID>/.
                    Defaults to "<RUN_MODE>_<UTC date>". The DAGs pass full_{{ ds }}
                    and daily_{{ ds }}.
    PAGES           comma-separated page types. Default: all (full) or
                    about,careers,blog (daily).
    COMPANY_ID / COMPANY_IDS   restrict to specific seed company_ids.
    RAW_LOCAL_DIR   write to this directory (e.g. data/raw) instead of GCS - Lab 1's
                    "or locally for dev".
    GCP_PROJECT_ID  selects the <project>-raw-data bucket when writing to GCS.

Layout written (see raw_store.py):
    <company_id>/<page>.txt|.html, <company_id>/metadata.json,
    <company_id>/runs/<RUN_ID>/run_manifest.json (+ changed pages)

Previously this ignored RUN_MODE, RUN_ID and PAGES entirely: every daily run did a
full scrape of all ten page types and overwrote the full-load output, and the DAG's
per-company check looked for a folder nothing wrote.
"""
import os
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from .raw_store import GCSStore, LocalStore, load_metadata, previous_page_urls, publish_scrape

ALL_PAGES = [
    "homepage", "about", "product", "careers", "blog",
    "pricing", "customers", "partners", "press", "team",
]
DAILY_DEFAULT_PAGES = ["about", "careers", "blog"]
SEED_PATH = Path(__file__).resolve().parents[2] / "data" / "forbes_ai50_seed.json"


def resolve_run_config(env=os.environ) -> dict:
    """Derive run mode, run id and page list from the environment."""
    run_mode = (env.get("RUN_MODE") or "full").strip().lower()
    run_id = (env.get("RUN_ID") or "").strip() or (
        f"{run_mode}_{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
    )
    pages_env = (env.get("PAGES") or "").strip()
    if pages_env:
        pages = [p.strip() for p in pages_env.split(",") if p.strip()]
        unknown = sorted(set(pages) - set(ALL_PAGES))
        if unknown:
            raise ValueError(f"Unknown page types in PAGES: {', '.join(unknown)}")
    else:
        pages = list(ALL_PAGES) if run_mode == "full" else list(DAILY_DEFAULT_PAGES)
    if "/" in run_id or run_id in (".", ".."):
        raise ValueError(f"RUN_ID must be a single path segment, got {run_id!r}")
    return {"run_mode": run_mode, "run_id": run_id, "pages": pages}


def select_companies(seed: list, env=os.environ) -> list:
    """Seed records this task should process.

    Cloud Run runs the job as N parallel tasks; each takes every Nth company. Striding
    replaces contiguous slicing, which gave every task but the last zero companies
    whenever there were fewer companies than tasks.
    """
    if env.get("COMPANY_ID"):
        wanted = [env["COMPANY_ID"].strip()]
    elif env.get("COMPANY_IDS"):
        wanted = [c.strip() for c in env["COMPANY_IDS"].split(",") if c.strip()]
    else:
        wanted = [c["company_id"] for c in seed]

    by_id = {c["company_id"]: c for c in seed}
    missing = [cid for cid in wanted if cid not in by_id]
    for cid in missing:
        print(f"❌ Company {cid} not found in seed data")
    companies = [by_id[cid] for cid in wanted if cid in by_id]

    task_index = int(env.get("CLOUD_RUN_TASK_INDEX", "0"))
    task_count = int(env.get("CLOUD_RUN_TASK_COUNT", "1"))
    if task_count > 1:
        companies = companies[task_index::task_count]
        print(f"📊 Task {task_index + 1}/{task_count}: {len(companies)} companies")
    return companies


def make_store(env=os.environ):
    local_dir = env.get("RAW_LOCAL_DIR")
    if local_dir:
        print(f"💾 Writing raw data to local directory {local_dir}")
        return LocalStore(Path(local_dir)), None

    from google.cloud import storage

    project_id = env.get("GCP_PROJECT_ID", "gen-lang-client-0653324487")
    bucket = storage.Client(project=project_id).bucket(f"{project_id}-raw-data")
    print(f"☁️  Writing raw data to gs://{bucket.name}")
    return GCSStore(bucket), bucket


def load_seed(bucket=None) -> list:
    if SEED_PATH.exists():
        return json.loads(SEED_PATH.read_text())
    if bucket is not None:
        return json.loads(bucket.blob("forbes_ai50_seed.json").download_as_text())
    raise FileNotFoundError(f"Seed not found at {SEED_PATH}")


def scrape_one(
    company: dict,
    config: dict,
    store,
    seed: list,
    scraper_factory=None,
    work_dir_root: Path = Path("/tmp/raw"),
) -> dict:
    """Scrape and publish one company.

    A failed scrape is recorded in the run manifest rather than raised. Storage errors
    do raise: they mean the job cannot record anything, which is a job failure.
    """
    if scraper_factory is None:
        from .playwright_scraper import PlaywrightScraper

        scraper_factory = lambda: PlaywrightScraper(headless=True)  # noqa: E731
    company_id = company["company_id"]
    work_root = Path(work_dir_root) / config["run_id"]
    work_dir = work_root / company_id
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    preferred = previous_page_urls(load_metadata(store, company_id))
    result = {"success": {}}
    try:
        with scraper_factory() as scraper:
            result = scraper.scrape_company(
                company_id=company_id,
                company_name=company.get("company_name", "Unknown"),
                website=company["website"],
                output_dir=work_root,
                forbes_data=seed,
                page_types=config["pages"],
                preferred_urls=preferred,
            )
    except Exception as exc:  # noqa: BLE001 - recorded per company, run continues
        print(f"   ❌ Scrape error: {exc}")

    manifest = publish_scrape(
        store=store,
        company=company,
        scrape_dir=work_dir,
        scrape_result=result,
        run_id=config["run_id"],
        run_mode=config["run_mode"],
        attempted_pages=config["pages"],
    )
    shutil.rmtree(work_dir, ignore_errors=True)
    return manifest


def main() -> int:
    """Main entry point for the scraping job. Returns a process exit code."""
    config = resolve_run_config()
    store, bucket = make_store()
    seed = load_seed(bucket)
    companies = [c for c in select_companies(seed) if c.get("website")]

    if not companies:
        print("❌ No companies to scrape")
        return 1

    print(f"🚀 {config['run_mode']} run {config['run_id']}: {len(companies)} companies, "
          f"pages={','.join(config['pages'])}")

    outcomes = []
    for index, company in enumerate(companies, start=1):
        print(f"\n🌐 [{index}/{len(companies)}] {company['company_name']} ({company['website']})")
        manifest = scrape_one(company, config, store, seed)
        ok = bool(manifest["changed"] or manifest["unchanged"])
        outcomes.append((company["company_name"], ok, manifest))
        print(f"   {'✅' if ok else '❌'} changed={manifest['changed']} "
              f"unchanged={manifest['unchanged']} failed={manifest['failed']}")

    succeeded = sum(1 for _, ok, _ in outcomes if ok)
    changed_pages = sum(len(m["changed"]) for _, _, m in outcomes)
    skipped_pages = sum(len(m["unchanged"]) for _, _, m in outcomes)
    print("\n" + "=" * 60)
    print(f"Scrape run {config['run_id']} complete: {succeeded}/{len(outcomes)} companies OK")
    print(f"Pages published: {changed_pages}; unchanged and skipped: {skipped_pages}")
    for name, ok, _ in outcomes:
        if not ok:
            print(f"  ✗ {name}: no page could be fetched")
    print("=" * 60)

    # Per-company failures (a site down, a bot wall) are expected: they are recorded in
    # each company's run manifest, and the DAG's verification task reports them and
    # fails the run past a threshold. The job deploys as 50 one-company tasks, so
    # failing a task for one unreachable site would fail the whole execution and skip
    # extraction for the other 49. Exit non-zero only when a multi-company task
    # fetched nothing at all, which points at the job rather than at the sites.
    return 1 if succeeded == 0 and len(outcomes) > 1 else 0


if __name__ == "__main__":
    sys.exit(main())
