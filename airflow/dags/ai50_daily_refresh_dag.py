"""AI50 daily refresh DAG (Lab 3).

Re-scrapes the key pages (About, Careers, Blog) for all Forbes AI 50 companies and
refreshes downstream artifacts. Each run gets its own subfolder,
<company_id>/runs/daily_<ds>/, holding a manifest of every page checked and copies of
the pages that changed. Only changed pages replace the current versions, so the
full-load output is never overwritten with identical content, and the extractor skips
companies with nothing new (no LLM cost on a quiet day).

Execution model: the heavy work runs in Cloud Run Jobs, not in the Airflow worker.
An earlier version imported the scraper and RAG pipeline directly and ran 50 Playwright
browsers in-process; those imports could not resolve in Cloud Composer, where only
airflow/dags/ is uploaded and the src/backend package never ships.

Schedule: 0 3 * * * (daily at 03:00 UTC), as Lab 3 requires. If a deployment does not
need a daily cadence, pause the DAG in the Airflow UI rather than editing this schedule -
the definition itself is a graded requirement.

Tasks:
    load_company_list    -> read the seed list, publish ids, names and count
    refresh_key_pages    -> Cloud Run Job: ai50-scraper, RUN_MODE=daily (delta)
    extract_structured   -> Cloud Run Job: ai50-extractor, changed companies only;
                            writes payloads/<company_id>.json (Lab 11)
    update_vector_db     -> Cloud Run Job: ai50-rag-index-builder
    log_completion       -> per-company success/failure from the run manifests
"""
from __future__ import annotations

from datetime import datetime, timedelta

from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.providers.google.cloud.operators.cloud_run import (
    CloudRunExecuteJobOperator,
)

# Shared config and helpers. This must NOT import ai50_full_ingest_dag: importing a
# module that builds a DAG at import time registers that DAG a second time, and Airflow
# rejects it with AirflowDagDuplicatedIdException, taking both DAGs down.
# ai50_common defines no DAG.
from ai50_common import (
    EXTRACTOR_JOB_NAME,
    GCP_PROJECT_ID,
    GCP_REGION,
    RAG_INDEX_JOB_NAME,
    SCRAPER_JOB_NAME,
    connect_gcs,
    load_company_list,
    verify_run,
)

# Lab 3: refresh only the pages that change often.
KEY_PAGES = "about,careers,blog"

DEFAULT_ARGS = {
    "owner": "airflow",
    "depends_on_past": False,
    "email_on_failure": False,
    "email_on_retry": False,
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
}


def log_completion(**context) -> dict:
    """Log per-company refresh success or failure (Lab 3 requirement).

    Reads the run manifest the scraper writes for every company it attempts under
    <company_id>/runs/daily_<ds>/. A company with no manifest, or whose pages all
    failed, is reported as a failure rather than assumed successful; "unchanged" is a
    success - the page was fetched and found identical.
    """
    companies = context["ti"].xcom_pull(key="companies", task_ids="load_company_list") or []
    run_id = f"daily_{context['ds']}"

    hook = connect_gcs()
    if hook is None:
        print("Cannot verify refresh: no GCS access from this Airflow environment")
        return {"run_id": run_id, "succeeded": 0, "failed": 0, "skipped": True}

    print(f"DAILY REFRESH — {run_id}")
    return verify_run(hook, companies, run_id)


with DAG(
    dag_id="ai50_daily_refresh_dag",
    default_args=DEFAULT_ARGS,
    description="Daily refresh of Forbes AI 50 companies (About, Careers, Blog)",
    start_date=datetime(2025, 11, 7),
    schedule="0 3 * * *",
    catchup=False,
    tags=["ai50", "orbit", "daily"],
) as dag:

    t1_load = PythonOperator(
        task_id="load_company_list",
        python_callable=load_company_list,
    )

    t2_refresh = CloudRunExecuteJobOperator(
        task_id="refresh_key_pages",
        project_id=GCP_PROJECT_ID,
        region=GCP_REGION,
        job_name=SCRAPER_JOB_NAME,
        overrides={
            "container_overrides": [
                {
                    "env": [
                        {"name": "GCP_PROJECT_ID", "value": GCP_PROJECT_ID},
                        {"name": "RUN_MODE", "value": "daily"},
                        {"name": "RUN_ID", "value": "daily_{{ ds }}"},
                        {"name": "PAGES", "value": KEY_PAGES},
                    ]
                }
            ]
        },
    )

    t3_extract = CloudRunExecuteJobOperator(
        task_id="extract_structured",
        project_id=GCP_PROJECT_ID,
        region=GCP_REGION,
        job_name=EXTRACTOR_JOB_NAME,
        overrides={
            "container_overrides": [
                {
                    "env": [
                        {"name": "GCP_PROJECT_ID", "value": GCP_PROJECT_ID},
                        {"name": "RUN_ID", "value": "daily_{{ ds }}"},
                    ]
                }
            ]
        },
    )

    t4_update_index = CloudRunExecuteJobOperator(
        task_id="update_vector_db",
        project_id=GCP_PROJECT_ID,
        region=GCP_REGION,
        job_name=RAG_INDEX_JOB_NAME,
        overrides={
            "container_overrides": [
                {
                    "env": [
                        {"name": "GCP_PROJECT_ID", "value": GCP_PROJECT_ID},
                        {"name": "RUN_ID", "value": "daily_{{ ds }}"},
                    ]
                }
            ]
        },
    )

    t5_log = PythonOperator(
        task_id="log_completion",
        python_callable=log_completion,
        trigger_rule="all_done",
    )

    t1_load >> t2_refresh >> t3_extract >> t4_update_index >> t5_log
