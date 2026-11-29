"""Shared configuration and helpers for the AI50 DAGs.

This module deliberately defines NO DAG object.

A DAG file must never import another DAG file: Airflow's DagBag collects every DAG
found in a module's globals, so importing a module that builds a DAG at import time
registers that DAG twice and Airflow rejects the second one with
AirflowDagDuplicatedIdException. Shared code therefore lives here, and both DAGs
import from this module instead of from each other.

`.airflowignore` excludes this file from DAG parsing. It remains importable, because
Airflow puts the DAGs folder on sys.path.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

GCP_PROJECT_ID = os.getenv("GCP_PROJECT_ID", "gen-lang-client-0653324487")
GCP_REGION = os.getenv("GCP_REGION", "us-central1")

SCRAPER_JOB_NAME = "ai50-scraper"
EXTRACTOR_JOB_NAME = "ai50-extractor"
RAG_INDEX_JOB_NAME = "ai50-rag-index-builder"

RAW_BUCKET = f"{GCP_PROJECT_ID}-raw-data"
SEED_OBJECT = "forbes_ai50_seed.json"

# Fail a run's verification task when more than this share of companies failed. Some
# sites are always down or behind a bot wall, so a handful of failures is normal and
# is logged per company; a majority failing means the job itself is broken.
MAX_FAILURE_RATIO = float(os.getenv("AI50_MAX_FAILURE_RATIO", "0.5"))


def company_slug(name: str) -> str:
    """Human-readable form of a company name.

    Not a storage key: the scraper writes every company under its seed company_id
    (a UUID). Verification used to look under raw/<slug>/, which nothing writes, and
    reported all 50 companies missing after a successful scrape.
    """
    return name.lower().replace(" ", "_").replace(".", "").replace("&", "and")


def run_manifest_object(company_id: str, run_id: str) -> str:
    """Where the scraper records one company's outcome for one run (see raw_store.py)."""
    return f"{company_id}/runs/{run_id}/run_manifest.json"


def read_seed() -> list[dict]:
    """Read the Forbes AI 50 seed list.

    Prefers GCS (production), falling back to a file in the repo (local Airflow).
    Deliberately imports nothing from src/backend, which is not shipped to Composer.
    """
    try:
        from airflow.providers.google.cloud.hooks.gcs import GCSHook

        hook = GCSHook()
        if hook.exists(bucket_name=RAW_BUCKET, object_name=SEED_OBJECT):
            return json.loads(hook.download(bucket_name=RAW_BUCKET, object_name=SEED_OBJECT))
    except Exception as exc:  # noqa: BLE001 - local runs legitimately have no GCS
        print(f"GCS seed unavailable ({exc}); falling back to a local file")

    for candidate in (
        Path(__file__).resolve().parent / SEED_OBJECT,
        Path(__file__).resolve().parents[2] / "data" / SEED_OBJECT,
        Path("data") / SEED_OBJECT,
    ):
        if candidate.exists():
            print(f"Loaded seed from {candidate}")
            return json.loads(candidate.read_text())

    raise FileNotFoundError(
        f"Could not find {SEED_OBJECT} in gs://{RAW_BUCKET}/ or on local disk"
    )


def load_company_list(**context) -> int:
    """Publish the company list for downstream verification.

    Shared by both DAGs: each pushes the same two XCom keys.
    """
    companies = read_seed()
    records = [
        {"company_id": c["company_id"], "company_name": c["company_name"]}
        for c in companies
        if c.get("company_id") and c.get("company_name")
    ]
    names = [r["company_name"] for r in records]

    print(f"Loaded {len(names)} companies from the seed list")
    context["ti"].xcom_push(key="company_names", value=names)
    context["ti"].xcom_push(key="companies", value=records)
    context["ti"].xcom_push(key="company_count", value=len(names))
    return len(names)


def connect_gcs():
    """A GCSHook that has been shown to work, or None when GCS is unreachable.

    Credentials are resolved lazily, so constructing GCSHook() almost never fails; the
    error surfaces on the first real call. That call is made here, inside the try, so
    a local Airflow with no GCP credentials takes the skip path instead of crashing.
    Errors after this probe are real failures and are not swallowed.
    """
    try:
        from airflow.providers.google.cloud.hooks.gcs import GCSHook

        hook = GCSHook()
        hook.exists(bucket_name=RAW_BUCKET, object_name=SEED_OBJECT)
        return hook
    except Exception as exc:  # noqa: BLE001 - local runs legitimately have no GCS
        print(f"GCS unavailable ({type(exc).__name__}: {exc})")
        return None


def verify_run(hook, companies: list[dict], run_id: str) -> dict:
    """Report each company's outcome for a run from its run manifest.

    A company counts as succeeded when at least one page was fetched (changed or
    unchanged), and as failed when its manifest shows every page failed or when no
    manifest exists (the scraper never reached it). Raises when the failure share
    exceeds MAX_FAILURE_RATIO, so a broken run turns the DAG red instead of passing.
    """
    from airflow.exceptions import AirflowException

    succeeded, failed = [], []
    pages_changed = pages_unchanged = 0
    for company in companies:
        name, company_id = company["company_name"], company["company_id"]
        obj = run_manifest_object(company_id, run_id)
        if not hook.exists(bucket_name=RAW_BUCKET, object_name=obj):
            failed.append(name)
            print(f"  ✗ {name}: no run manifest at gs://{RAW_BUCKET}/{obj}")
            continue

        manifest = json.loads(hook.download(bucket_name=RAW_BUCKET, object_name=obj))
        changed, unchanged = manifest.get("changed", []), manifest.get("unchanged", [])
        pages_changed += len(changed)
        pages_unchanged += len(unchanged)
        if changed or unchanged:
            succeeded.append(name)
            print(f"  ✓ {name}: changed={changed} unchanged={unchanged} "
                  f"failed={manifest.get('failed', [])}")
        else:
            failed.append(name)
            print(f"  ✗ {name}: every page failed ({manifest.get('failed', [])})")

    total = len(companies)
    print("=" * 60)
    print(f"Run {run_id}: ✓ {len(succeeded)}/{total} succeeded, ✗ {len(failed)}/{total} failed")
    print(f"Pages published: {pages_changed}; unchanged and skipped: {pages_unchanged}")
    if failed:
        print(f"Failed companies: {', '.join(failed)}")

    result = {
        "run_id": run_id,
        "succeeded": len(succeeded),
        "failed": len(failed),
        "failed_names": failed,
        "pages_changed": pages_changed,
        "pages_unchanged": pages_unchanged,
    }
    if total and len(failed) / total > MAX_FAILURE_RATIO:
        raise AirflowException(
            f"{len(failed)}/{total} companies failed in run {run_id}, above the "
            f"{MAX_FAILURE_RATIO:.0%} threshold (AI50_MAX_FAILURE_RATIO)"
        )
    return result
