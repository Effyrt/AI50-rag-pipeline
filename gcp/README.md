# gcp/ — deployment scripts

Scripts that stand up the pipeline on Google Cloud. Run them from the **repo root**, in
this order. The step-by-step walkthrough is in [`docs/GCP_DEPLOYMENT_GUIDE.md`](../docs/GCP_DEPLOYMENT_GUIDE.md).

| Script | What it does |
|---|---|
| `setup_gcp.sh` | Enables APIs; creates the raw, structured and dashboards buckets; stores the OpenAI key in Secret Manager; uploads the seed list; creates one service account per workload with bucket-scoped access |
| `build_and_deploy.sh` | Builds all five images and deploys three Cloud Run **Jobs** (`ai50-scraper`, `ai50-extractor`, `ai50-rag-index-builder`) and two Cloud Run **services** (`ai50-api`, `ai50-ui`) |
| `setup_scheduler.sh` | Schedules the three jobs with Cloud Scheduler (weekly by default, within the free tier) |
| `setup_composer.sh` | Optional: hosted Airflow (Cloud Composer). No free tier, so not on the default path |

## What runs where

```
Cloud Scheduler (or the Airflow DAGs)
  │
  ├─ ai50-scraper            Playwright; one task per company
  │     writes gs://<project>-raw-data/<company_id>/...
  ├─ ai50-extractor          instructor + pydantic, 5 passes
  │     reads  raw-data/<company_id>/...
  │     writes gs://<project>-structured-data/<company_id>.json
  │            gs://<project>-structured-data/payloads/<company_id>.json
  └─ ai50-rag-index-builder  Chroma + all-MiniLM-L6-v2 (local embeddings)
        reads  raw-data/<company_id>/<page>.txt
        writes gs://<project>-raw-data/vector_index/

ai50-api (FastAPI)   reads payloads and vector_index/, writes rag/dashboards/
ai50-ui  (Streamlit) calls ai50-api over HTTP only
```

## Raw-data layout

```
<company_id>/                    # the seed's UUID, never a name slug
├── <page>.txt / <page>.html     # current version of each page
├── metadata.json                # per-page source_url, crawled_at, content hash
└── runs/
    ├── full_<date>/             # one folder per run (Lab 3)
    │   ├── run_manifest.json    # every page attempted: changed / unchanged / failed
    │   └── <page>.txt|.html     # pages that changed in this run
    └── daily_<date>/...
```

A daily run (`RUN_MODE=daily`) re-scrapes About, Careers and Blog, hashes each page's
clean text, and publishes only pages that changed. The extractor then re-extracts only
companies with changes. The DAGs report each company's outcome from its
`run_manifest.json`.

## Service accounts

`setup_gcp.sh` creates one identity per workload. Grants are on specific buckets, never
project-wide, and none of the workloads uses the default compute account (which holds
project Editor).

| Identity | raw-data | structured-data | openai-api-key |
|---|---|---|---|
| `ai50-scraper-sa` | read/write | – | – |
| `ai50-extractor-sa` | read | read/write | read |
| `ai50-rag-indexer-sa` | read/write | – | – |
| `ai50-api-sa` | read | read/write | read |
| `ai50-ui-sa` | – | – | – |

## Running a job by hand

```bash
# One company, full scrape
gcloud run jobs execute ai50-scraper --region=us-central1 --wait \
  --update-env-vars=COMPANY_ID=cb8d08ba-1dbb-4078-90bc-7a4fa3161905

# Delta refresh of the key pages for every company
gcloud run jobs execute ai50-scraper --region=us-central1 --wait \
  --update-env-vars=RUN_MODE=daily,RUN_ID=daily_$(date -u +%F)

gcloud run jobs execute ai50-extractor --region=us-central1 --wait
gcloud run jobs execute ai50-rag-index-builder --region=us-central1 --wait

gcloud run jobs executions list --region=us-central1 --limit=5
```

## Scraping locally instead of to GCS

Lab 1 allows local storage for development. The same job writes the same layout to
local disk when `RAW_LOCAL_DIR` is set (needs Playwright's Chromium installed):

```bash
RAW_LOCAL_DIR=data/raw COMPANY_IDS=cb8d08ba-1dbb-4078-90bc-7a4fa3161905 \
  python -m src.backend.scraper_gcp
```
