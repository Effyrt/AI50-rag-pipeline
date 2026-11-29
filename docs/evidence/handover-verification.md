# Handover verification (roadmap T-6.3) — partial

**Date:** 2026-11-29 · **Commit verified:** `0441c78` on `claude/loving-ramanujan-honpkq`, plus
the fixes it led to (listed under each step) · **Performed by:** Claude Code, in a cloud dev
container with no `OPENAI_API_KEY`, no GCP credentials, and outbound access limited by a
network policy (`huggingface.co`, `api.openai.com`, `download.pytorch.org` and company
websites blocked).

T-6.3 asks for six steps. Three passed here, one passed in part, and two need
credentials. **This is not the full handover check.** That still needs someone with an
API key and GCP access, ideally whoever wrote the least of the code.

| # | Step | Result |
|---|---|---|
| 1 | Fresh clone into a new directory | ✅ |
| 2 | Follow `README.md` exactly | ✅ on Python 3.11, after the fixes below. ❌ on Python 3.13 as originally documented |
| 3 | `docker compose up` → both services respond | ◐ compose config validated; UI image built; API image not built (PyTorch index blocked here) |
| 4 | Generate one dashboard per pipeline | ◐ Structured renders all 8 sections from **sample** data; RAG blocked (embedding model download denied by network policy) |
| 5 | Run both DAGs against local Airflow | ◐ All 3 DAGs parse with Airflow 2.9.3; credential-free tasks run; Cloud Run tasks need GCP |
| 6 | `pytest` green | ✅ 204 passed, 1 skipped in the clean clone (211 after later commits) |

---

## 1. Fresh clone

```
$ git clone --branch claude/loving-ramanujan-honpkq <repo> clone311
$ git log --oneline -1
0441c78 Bring the docs in line with the data layout, jobs and identities
```

## 2. Follow the README

The README said "Python 3.10+" and `python -m venv .venv`.

**Python 3.13 (the container's default `python3`): fails.**

```
$ python3 --version
Python 3.13.18
$ python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
  ERROR: Failed building wheel for greenlet
× Failed to build installable wheels for some pyproject.toml based projects
╰─> greenlet
```

greenlet (pulled in by the pinned `playwright==1.47.0`) does not compile against 3.13, and
`numpy==1.26.4` has no 3.13 wheels. **Fixed in `9db113e`:** the README now says Python 3.11
(3.10–3.12 work), uses `python3.11 -m venv`, and `.python-version` pins 3.11.

**Python 3.11: installs.**

```
$ python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt
py3.11 pip exit: 0
$ cp .env.example .env
```

Following the README's test step then exposed a conflict:

```
$ pip install -r requirements-dev.txt
kubernetes 36.0.3 requires pyyaml>=6.0.3, but you have pyyaml 6.0.2 which is incompatible.
```

**Fixed:** `requirements-dev.txt` pins `PyYAML==6.0.3`. After that, `pip check` reports
`No broken requirements found.`

### API (`uvicorn src.backend.api:app`)

```
$ curl localhost:8000/
{'status': 'operational', 'data_source': 'local disk (.../clone311/data)'}

$ curl localhost:8000/companies
total_count: 50 | structured_available: 0 | rag_available: 1     <- see below

$ curl -X POST localhost:8000/dashboard/structured -d '{"company_name":"Abridge"}'
{"detail":"Structured data not found for 'Abridge'. Looked for
 cb8d08ba-1dbb-4078-90bc-7a4fa3161905.json in local disk (.../clone311/data)."}  [HTTP 404]

$ curl -X POST localhost:8000/dashboard/structured -d '{"company_name":"No Such Co"}'
{"detail":"Company 'No Such Co' not found in the Forbes AI 50 seed list"}  [HTTP 404]
```

`rag_available: 1` on a fresh clone was wrong. Running `pytest`
had written `data/rag/abridge_dashboard.md` into the checkout: an existing API test called
`POST /dashboard/rag` from the repo root, and the endpoint now saves its output. **Fixed:**
the `api_client` fixture runs each test in an empty temporary directory, and a
session-level guard fails the run if any test writes into the repo's `data/`.

### Streamlit (`streamlit run src/frontend/streamlit_app.py`)

The first load crashed rendering the company table:

```
ImportError: pyarrow requires NumPy 2.0 or newer, found 1.26.4
```

`pyarrow` is a transitive dependency of Streamlit and was unpinned, so it resolved to 26.0.1,
which requires NumPy 2. `requirements.txt` pins `numpy==1.26.4`. **Fixed:** `pyarrow==18.1.0`
is pinned in `requirements.txt` and `requirements-ui.txt` (works with NumPy 1.26.4; `pip check`
clean).

After the fix, driven in headless Chromium (Playwright):

```
status: API connected
h2 sections rendered: 10 ["⚙️ Controls","📊 Abridge","Company Overview","Business Model and GTM",
  "Funding & Investor Profile","Growth Momentum","Visibility & Market Sentiment",
  "Risks and Challenges","Outlook","Disclosure Gaps"]
rag column: shows "not generated" + button
generate button: 1
```

Two UI fixes came out of this:
- the Founded column showed years as "2,018" (number formatting), now `format="%d"`;
- a failed RAG generation showed only "500 Server Error". The UI now shows the API's
  explanation:

```
❌ RAG generation failed — HTTP 500: Dashboard generation error: (MaxRetryError(
"HTTPSConnectionPool(host='huggingface.co', port=443): Max retries exceeded ...
```

## 3. `docker compose up`

A Docker daemon was started in the container (no bridge networking).

- The README's route (`cd docker && docker compose up`) built the root `Dockerfile`, a
  Python 3.9 image that started only the API, and the root compose file's UI service
  waited on a health check calling `curl`, which that image did not install. **Fixed in
  `9db113e`.**
- `docker compose config` now resolves identically from the repo root and from `docker/`:
  `api` (docker/Dockerfile.api, 8000:8000) and `ui` (docker/Dockerfile.ui, 8501:8501,
  `API_BASE=http://api:8000`, gated on the API's health).
- `docker/Dockerfile.ui` **built successfully**. To let pip download through this sandbox's
  proxy, the build used a throwaway copy with two added lines (proxy CA + `HTTPS_PROXY`);
  the committed file is unchanged.
- `docker/Dockerfile.api` and the root `Dockerfile` were **not built**: both install CPU-only
  torch from `download.pytorch.org`, which this sandbox's network policy blocks.
- `docker compose up` itself was not run: the daemon here has no container networking.

## 4. One dashboard per pipeline

- **Structured:** no pipeline output exists without an OpenAI key, so the repo's own
  `data/starter_payload.json` (example data, not Abridge's) was copied to
  `data/payloads/<Abridge company_id>.json` to exercise the path. `POST /dashboard/structured`
  returned 200 with all 8 required sections, and the Streamlit view rendered them. **This
  shows the plumbing works. It is not a real Abridge dashboard.**
- **RAG:** `GET /rag/search` and `POST /dashboard/rag` fail because the
  `all-MiniLM-L6-v2` embedding model cannot be downloaded (`huggingface.co` → 403 from this
  sandbox's proxy). Also needs `OPENAI_API_KEY` for generation.

## 5. DAGs against local Airflow

Airflow 2.9.3 + `apache-airflow-providers-google`, installed with the official constraints
file (as `.github/workflows/dag-validation.yml` does), Python 3.11:

```
import errors: none
ai50_daily_refresh_dag 0 3 * * * ['load_company_list', 'refresh_key_pages', 'extract_structured',
                                  'update_vector_db', 'log_completion']
ai50_full_ingest_dag   @once     ['load_company_list', 'scrape_company_pages', 'store_raw_to_cloud',
                                  'build_rag_index', 'generate_report']
ai50_structured_dag    None      ['scrape_all_companies', 'extract_all_companies']
```

`airflow tasks test ... 2026-11-28`:

```
ai50_full_ingest_dag load_company_list   Loaded 50 companies from the seed list      SUCCESS
ai50_full_ingest_dag store_raw_to_cloud  Skipping verification: no GCS access        SUCCESS
ai50_daily_refresh_dag load_company_list Loaded 50 companies from the seed list      SUCCESS
ai50_daily_refresh_dag log_completion    Cannot verify refresh: no GCS access        SUCCESS
```

`airflow tasks render` confirms the scraper is told which run folder to write, matching
what verification reads:

```
refresh_key_pages:     RUN_MODE=daily  RUN_ID=daily_2026-11-28  PAGES=about,careers,blog
scrape_company_pages:  RUN_ID=full_2026-11-28
```

The Cloud Run tasks (`scrape_company_pages`, `refresh_key_pages`, `extract_structured`,
`build_rag_index`, `update_vector_db`) were not run: they need deployed jobs and GCP
credentials.

GitHub Actions on the pushed branch: **CI** and **Airflow DAG validation** both passed on
`0441c78`.

## 6. `pytest`

```
$ pip install -r requirements-dev.txt && pytest tests/
204 passed, 1 skipped
```

(211 passed after the Docker-config, dependency-pin and test-isolation commits that followed.)

---

## What a credentialed verifier still needs to do

1. Set `OPENAI_API_KEY`; run `./gcp/setup_gcp.sh` and `./gcp/build_and_deploy.sh`.
2. Run the full-ingest DAG (or `gcloud run jobs execute ai50-scraper`), then the extractor
   and RAG index jobs; confirm `<company_id>/runs/full_<date>/run_manifest.json` objects.
3. Run a daily refresh twice and record how many pages the second run skipped (T-4.6).
4. Generate both dashboards for 5+ companies with `scripts/run_eval.py`; a named person
   scores factual accuracy and readability; fill in `EVAL.md` (T-1.2) and write the
   reflection (T-1.3).
5. `docker compose up` on a machine with normal network access; record both URLs from the
   Cloud Run deploy in the README (T-1.6).
