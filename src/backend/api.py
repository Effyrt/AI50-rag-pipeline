"""
FastAPI application for PE Dashboard
Provides RAG and Structured pipeline endpoints with GCS integration
"""
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Dict, Optional, List
import json
import os
import threading
from pathlib import Path
from datetime import datetime

# GCS is optional: the API falls back to local disk when it is unavailable or
# unconfigured, so google-cloud-storage is imported lazily inside get_gcs_client()
# rather than at module scope. A missing or broken GCS install must not stop the API
# from serving local data.

# Import pipelines.
# RAGPipeline is imported lazily inside get_rag_pipeline() rather than here: importing
# it pulls in langchain, chromadb and sentence-transformers and downloads an embedding
# model on first construction. Serving /companies or /dashboard/structured needs none
# of that, and neither does the test suite.
from . import company_registry

# Initialize FastAPI
app = FastAPI(
    title="PE Dashboard API",
    description="Forbes AI 50 Private Equity Dashboard System",
    version="1.0.0"
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize GCS client
gcs_client = None
BUCKET_NAME = os.getenv("GCS_BUCKET_NAME", "ai50-dashboard-data")

def get_gcs_client():
    """Get or create the GCS client, or None when GCS is unavailable.

    Returning None is a supported state: callers fall back to local disk.
    """
    global gcs_client
    if gcs_client is None:
        try:
            from google.cloud import storage
            from google.oauth2 import service_account

            credentials_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
            if credentials_path:
                credentials = service_account.Credentials.from_service_account_file(credentials_path)
                gcs_client = storage.Client(credentials=credentials)
            else:
                # Application Default Credentials
                gcs_client = storage.Client()
        except Exception as e:
            print(f"Warning: GCS client initialization failed: {e}")
            gcs_client = None
    return gcs_client

# Initialize RAG pipeline (singleton)
rag_pipeline = None

# Cache for structured data file existence checks
_structured_files_cache = None

def get_structured_files_cache():
    """Get cached set of available structured data files"""
    global _structured_files_cache
    if _structured_files_cache is None:
        _structured_files_cache = set()
        try:
            structured_dir = Path("data/structured")
            if structured_dir.exists():
                # Get all .json files and extract company IDs from filenames
                for file_path in structured_dir.glob("*.json"):
                    company_id = file_path.stem  # Remove .json extension
                    _structured_files_cache.add(company_id)
        except Exception as e:
            print(f"Error building structured files cache: {e}")
    return _structured_files_cache

def get_rag_pipeline():
    """Get or create the RAG pipeline instance.

    Imported here rather than at module scope so the heavy RAG dependency tree is
    only loaded when a RAG endpoint is actually called.
    """
    global rag_pipeline
    if rag_pipeline is None:
        # Sync endpoints run in a thread pool, so two first requests can arrive together;
        # without the lock both would download the index into the same directory.
        with _rag_init_lock:
            if rag_pipeline is None:
                from .rag_pipeline import RAGPipeline

                hydrate_vector_index(VECTOR_DB_PATH)
                rag_pipeline = RAGPipeline(vector_db_path=str(VECTOR_DB_PATH))
    return rag_pipeline


_rag_init_lock = threading.Lock()


# The RAG index builder job uploads the Chroma store to gs://<bucket>/vector_index/.
# A Cloud Run instance starts with an empty disk, so without this the deployed API
# would answer every RAG request from an empty index.
VECTOR_DB_PATH = Path(os.getenv("VECTOR_DB_PATH", "data/vector_db"))


def hydrate_vector_index(local_dir: Path) -> int:
    """Download the vector index from GCS when configured and not already present.

    Configured by VECTOR_INDEX_BUCKET (and optionally VECTOR_INDEX_PREFIX, default
    "vector_index"). Returns the number of files downloaded; 0 when unconfigured or
    when a local index already exists, so local development is unaffected.
    """
    bucket_name = os.getenv("VECTOR_INDEX_BUCKET")
    if not bucket_name:
        return 0
    if local_dir.exists() and any(local_dir.iterdir()):
        return 0

    client = get_gcs_client()
    if client is None:
        print("[api] VECTOR_INDEX_BUCKET set but GCS is unavailable; RAG index will be empty")
        return 0

    prefix = os.getenv("VECTOR_INDEX_PREFIX", "vector_index").strip("/") + "/"
    downloaded = 0
    for blob in client.bucket(bucket_name).list_blobs(prefix=prefix):
        if blob.name.endswith("/"):
            continue
        target = local_dir / blob.name[len(prefix):]
        target.parent.mkdir(parents=True, exist_ok=True)
        blob.download_to_filename(str(target))
        downloaded += 1
    print(f"[api] hydrated vector index: {downloaded} files from gs://{bucket_name}/{prefix}")
    return downloaded


# ============================================================
# Request/Response Models
# ============================================================

class DashboardRequest(BaseModel):
    company_name: str
    top_k: int = 20

class DashboardResponse(BaseModel):
    company_name: str
    pipeline: str
    dashboard: str
    generated_at: str
    retrieved_chunks: Optional[int] = None

class CompanyInfo(BaseModel):
    company_id: str
    company_name: str
    founded_year: Optional[int] = None
    headquarters: Optional[str] = None
    industry: Optional[str] = None
    website: Optional[str] = None
    description: Optional[str] = None
    last_updated: Optional[str] = None
    structured_available: bool = False
    rag_available: bool = False

class CompaniesResponse(BaseModel):
    companies: List[CompanyInfo]
    total_count: int
    last_updated: str

class ComparisonResponse(BaseModel):
    company_name: str
    structured_dashboard: Optional[str] = None
    rag_dashboard: Optional[str] = None
    comparison_available: bool = False
    generated_at: str

class SearchHit(BaseModel):
    content: str
    company: str
    source: str
    # Cosine similarity: higher is a better match (1.0 = identical direction).
    score: Optional[float] = None
    # Raw distance from the vector store: lower is a better match.
    distance: Optional[float] = None

class SearchResponse(BaseModel):
    query: str
    company: Optional[str] = None
    k: int
    hit_count: int
    hits: List[SearchHit]


# ============================================================
# Helper Functions
# ============================================================

def gcs_configured() -> bool:
    """True when the API is configured to read from GCS rather than local disk."""
    return bool(os.getenv("GCS_BUCKET_NAME")) and get_gcs_client() is not None


def describe_data_source() -> str:
    """Human-readable description of where data is being read from.

    Used in 404 messages and logged at startup so it is never ambiguous whether a
    missing dashboard means "not in the bucket" or "not on this disk".
    """
    if gcs_configured():
        return f"GCS bucket gs://{BUCKET_NAME}"
    return f"local disk ({Path('data').resolve()})"


def log_data_source() -> None:
    """Log the active data source once, at startup."""
    print(f"[api] data source: {describe_data_source()}")
    if not gcs_configured():
        print("[api] GCS_BUCKET_NAME unset or client unavailable — using local data/ directory")


app.router.on_startup.append(log_data_source)


def load_from_gcs(blob_path: str) -> Optional[str]:
    """Load content from GCS blob"""
    try:
        client = get_gcs_client()
        if not client:
            return None

        bucket = client.bucket(BUCKET_NAME)
        blob = bucket.blob(blob_path)

        if blob.exists():
            return blob.download_as_text()
        return None
    except Exception as e:
        print(f"Error loading from GCS {blob_path}: {e}")
        return None


# Where structured data lives, in preference order.
#
# The assembled payload (Lab 6) is preferred because it is what the dashboard prompt is
# specified against (Lab 8). The extractor's raw output is accepted as a fallback: it
# carries the same records under "company" rather than "company_record", and
# generate_structured_dashboard_from_payload reads either.
#
# Paths match what the batch jobs actually write: extractor_gcp.py uploads
# <company_id>.json and payloads/<company_id>.json to the root of the structured
# bucket. The API previously read structured/payloads/<id>.json, an object nothing
# writes, so the deployed API never found structured data.
STRUCTURED_GCS_PATHS = ("payloads/{id}.json", "{id}.json")
STRUCTURED_LOCAL_PATHS = ("data/payloads/{id}.json", "data/structured/{id}.json")


def structured_data_exists(company_id: str) -> bool:
    """True if any structured representation exists for this company_id."""
    if not company_id:
        return False
    for template in STRUCTURED_LOCAL_PATHS:
        if Path(template.format(id=company_id)).exists():
            return True

    client = get_gcs_client()
    if client is None or not os.getenv("GCS_BUCKET_NAME"):
        return False
    try:
        bucket = client.bucket(BUCKET_NAME)
        return any(
            bucket.blob(template.format(id=company_id)).exists()
            for template in STRUCTURED_GCS_PATHS
        )
    except Exception as e:
        print(f"Error checking GCS structured data for {company_id}: {e}")
        return False


def load_structured_data(company_id: str) -> Optional[str]:
    """Load structured data for a company_id: GCS when configured, then local disk."""
    if not company_id:
        return None
    if os.getenv("GCS_BUCKET_NAME"):
        for template in STRUCTURED_GCS_PATHS:
            data = load_from_gcs(template.format(id=company_id))
            if data:
                return data

    for template in STRUCTURED_LOCAL_PATHS:
        local_path = Path(template.format(id=company_id))
        if local_path.exists():
            try:
                return local_path.read_text(encoding="utf-8")
            except Exception as e:
                print(f"Error reading {local_path}: {e}")
    return None


def save_rag_dashboard(company_name: str, dashboard: str) -> None:
    """Persist a generated RAG dashboard where load_rag_data() will find it.

    Nothing wrote these files before, so the comparison view's RAG column was empty
    for every company. Writes to GCS when configured (Cloud Run disks are ephemeral)
    and always to local disk. Failures are logged, not raised: the caller already has
    the dashboard to return.
    """
    filename = company_registry.slugify(company_name)
    if os.getenv("GCS_BUCKET_NAME"):
        client = get_gcs_client()
        if client is not None:
            try:
                client.bucket(BUCKET_NAME).blob(f"rag/dashboards/{filename}.md").upload_from_string(
                    dashboard, content_type="text/markdown"
                )
            except Exception as e:
                print(f"Error saving RAG dashboard to GCS for {company_name}: {e}")
    try:
        local_path = Path(f"data/rag/{filename}_dashboard.md")
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_text(dashboard, encoding="utf-8")
    except Exception as e:
        print(f"Error saving RAG dashboard locally for {company_name}: {e}")


def resolve_company(company_name: str) -> Dict:
    """Seed record for a company name (or id/slug), or 404."""
    company = company_registry.find_company(company_name, seed=get_companies_from_seed())
    if not company:
        raise HTTPException(
            status_code=404,
            detail=f"Company '{company_name}' not found in the Forbes AI 50 seed list",
        )
    return company


def load_rag_data(company_name: str) -> Optional[str]:
    """Load RAG data from GCS or local fallback"""
    # Try GCS first
    gcs_data = load_from_gcs(f"rag/dashboards/{company_name.lower().replace(' ', '_').replace('.', '').replace('&', 'and')}.md")
    if gcs_data:
        return gcs_data

    # Fallback to local file
    try:
        # Convert company name to filename format (lowercase, replace spaces with underscores, etc.)
        filename = company_name.lower().replace(' ', '_').replace('.', '').replace('&', 'and')
        local_path = Path(f"data/rag/{filename}_dashboard.md")
        if local_path.exists():
            with open(local_path, 'r', encoding='utf-8') as f:
                return f.read()
    except Exception as e:
        print(f"Error loading local RAG data for {company_name}: {e}")

    return None


def rag_data_exists(company_name: str) -> bool:
    """Check if RAG data exists (GCS or local)"""
    # Try GCS first
    try:
        client = get_gcs_client()
        if client:
            bucket = client.bucket(BUCKET_NAME)
            filename = company_name.lower().replace(' ', '_').replace('.', '').replace('&', 'and')
            blob = bucket.blob(f"rag/dashboards/{filename}.md")
            if blob.exists():
                return True
    except Exception:
        pass

    # Check local file
    try:
        filename = company_name.lower().replace(' ', '_').replace('.', '').replace('&', 'and')
        local_path = Path(f"data/rag/{filename}_dashboard.md")
        return local_path.exists()
    except Exception:
        return False


def get_companies_from_seed() -> List[Dict]:
    """Load companies from seed file"""
    try:
        seed_path = Path("data/forbes_ai50_seed.json")
        if seed_path.exists():
            with open(seed_path, 'r') as f:
                data = json.load(f)
                # The file is a direct array of company objects
                if isinstance(data, list):
                    return data
                else:
                    # Fallback in case structure changes
                    return data.get('companies', [])
        return []
    except Exception as e:
        print(f"Error loading seed file: {e}")
        return []

# ============================================================
# Health Check & Info Endpoints
# ============================================================

@app.get("/")
def read_root():
    """API health check and information"""
    return {
        "message": "PE Dashboard API is running",
        "version": "1.0.0",
        "status": "operational",
        "data_source": describe_data_source(),
        "endpoints": {
            "companies": "/companies - Get all companies list",
            "structured_dashboard": "/dashboard/structured - Generate structured dashboard",
            "rag_dashboard": "/dashboard/rag - Generate RAG dashboard",
            "rag_search": "/rag/search?q=&company=&k= - Query the vector index directly",
            "comparison": "/companies/{company_name}/comparison - Compare both dashboards"
        }
    }


@app.get("/companies", response_model=CompaniesResponse)
def get_companies():
    """Get list of all companies with metadata"""
    companies_data = get_companies_from_seed()
    companies = []

    for company in companies_data:
        company_id = company.get('company_id', '')  # Use actual UUID from seed file

        # Check if structured data exists (GCS or local fallback)
        structured_available = structured_data_exists(company_id)

        # Check if RAG data exists (GCS or local fallback)
        rag_available = rag_data_exists(company.get('company_name', ''))

        company_info = CompanyInfo(
            company_id=company_id,
            company_name=company.get('company_name', ''),
            founded_year=company.get('founded_year'),
            headquarters=f"{company.get('hq_city', '')}, {company.get('hq_country', '')}".strip(', '),
            industry=company.get('categories', [None])[0] if company.get('categories') else None,
            website=company.get('website', ''),
            structured_available=structured_available,
            rag_available=rag_available
        )
        companies.append(company_info)

    return CompaniesResponse(
        companies=companies,
        total_count=len(companies),
        last_updated=datetime.now().isoformat()
    )


# ============================================================
# RAG Pipeline Endpoints
# ============================================================

@app.get("/rag/search", response_model=SearchResponse)
def rag_search(q: str, company: Optional[str] = None, k: int = 5):
    """Query the vector index directly (Lab 4 retrieval test).

    Exposes RAGPipeline.search() so retrieval quality can be inspected
    independently of dashboard generation.

    Args:
        q: search query, e.g. "funding" or "leadership"
        company: optional company filter
        k: number of chunks to return
    """
    if not q or not q.strip():
        raise HTTPException(status_code=422, detail="Query parameter 'q' must not be empty")
    if k < 1 or k > 50:
        raise HTTPException(status_code=422, detail="Parameter 'k' must be between 1 and 50")

    # The index stores the seed's canonical name, and the filter is an exact match, so
    # "openai" or "OPENAI" must be resolved to "OpenAI" or it silently returns nothing.
    company_filter = resolve_company(company)["company_name"] if company else None

    try:
        rag = get_rag_pipeline()
        results = rag.search(query=q, company_name=company_filter, k=k)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Retrieval error: {str(e)}")

    hits = [
        SearchHit(
            content=r.get("content", ""),
            company=r.get("company", "unknown"),
            source=r.get("source", "unknown"),
            score=r.get("score"),
            distance=r.get("distance"),
        )
        for r in results
    ]

    return SearchResponse(
        query=q,
        company=company_filter,
        k=k,
        hit_count=len(hits),
        hits=hits,
    )


@app.post("/dashboard/rag", response_model=DashboardResponse)
def generate_rag_dashboard(request: DashboardRequest):
    """
    Generate PE dashboard using RAG pipeline (UNSTRUCTURED)
    
    Args:
        request: DashboardRequest with company_name and top_k
    
    Returns:
        Generated dashboard in markdown format
    """
    company_name = resolve_company(request.company_name)["company_name"]

    try:
        rag = get_rag_pipeline()
        dashboard = rag.generate_dashboard(
            company_name=company_name,
            top_k=request.top_k
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Dashboard generation error: {str(e)}"
        )

    save_rag_dashboard(company_name, dashboard)

    return DashboardResponse(
        company_name=company_name,
        pipeline="RAG (Unstructured)",
        dashboard=dashboard,
        generated_at=datetime.now().isoformat(),
        retrieved_chunks=request.top_k
    )


# ============================================================
# Structured Pipeline Endpoints
# ============================================================

@app.post("/dashboard/structured", response_model=DashboardResponse)
def generate_structured_dashboard(request: DashboardRequest):
    """
    Generate PE dashboard using structured pipeline

    Args:
        request: DashboardRequest with company_name

    Returns:
        Generated dashboard in markdown format
    """
    # Structured files are keyed by the seed's company_id (a UUID), not by a slug of
    # the name. This previously looked for "anthropic.json", which nothing writes, so
    # every real company returned 404.
    company = resolve_company(request.company_name)
    company_id = company["company_id"]

    payload_json = load_structured_data(company_id)

    if not payload_json:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Structured data not found for '{company['company_name']}'. "
                f"Looked for {company_id}.json in {describe_data_source()}."
            )
        )

    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=500,
            detail=f"Invalid structured data format for {request.company_name}"
        )

    try:
        dashboard = generate_structured_dashboard_from_payload(payload)
    except Exception as e:
        # Deliberately does not wrap HTTPException: the 404 above must stay a 404.
        # The previous bare `except Exception` around the whole body re-raised it
        # as a 500 with the 404 text embedded in the message.
        raise HTTPException(
            status_code=500,
            detail=f"Error generating structured dashboard: {str(e)}"
        )

    return DashboardResponse(
        company_name=company["company_name"],
        pipeline="Structured",
        dashboard=dashboard,
        generated_at=datetime.now().isoformat()
    )

def generate_structured_dashboard_from_payload(payload: Dict) -> str:
    """Generate dashboard markdown from structured payload aligned to required sections."""
    # The Payload model (models.py) and payload_assembler.py both use "company_record".
    # This previously read payload['company'], a key the assembler never writes, so every
    # field in the rendered dashboard fell through to "Not disclosed" regardless of the
    # data. "company" is still accepted as a fallback for any hand-written payloads.
    company = payload.get('company_record') or payload.get('company') or {}
    events = payload.get('events', []) or []
    snapshots = payload.get('snapshots', []) or []
    snapshot = snapshots[0] if snapshots else {}
    visibility_top = payload.get('visibility', {}) if isinstance(payload.get('visibility'), dict) else {}
    visibility_company = company.get('visibility', {}) if isinstance(company.get('visibility'), dict) else {}
    visibility = {**visibility_top, **visibility_company}

    def fmt_currency(value):
        try:
            return f"${value:,.0f}"
        except Exception:
            return "Not disclosed"

    # 1) Company Overview
    overview = []
    overview.append(f"- **Legal Name / Brand**: {company.get('legal_name', 'Not disclosed')} / {company.get('brand_name', 'Not disclosed')}")
    hq = ", ".join(list(filter(None, [company.get('hq_city'), company.get('hq_state'), company.get('hq_country')])))
    overview.append(f"- **Headquarters**: {hq or 'Not disclosed'}")
    overview.append(f"- **Founded**: {company.get('founded_year', 'Not disclosed')}")
    overview.append(f"- **Categories**: {', '.join(company.get('categories', [])) or 'Not disclosed'}")
    positioning = company.get('competitive_differentiation') or (", ".join(company.get('related_companies', [])) if company.get('related_companies') else None)
    overview.append(f"- **Related Companies / Positioning**: {positioning or 'Not disclosed'}")

    # 2) Business Model and GTM
    bmodel = []
    bmodel.append(f"- **Who they sell to**: {', '.join(company.get('target_customer_segments', [])) or 'Not disclosed'}")
    pricing_tiers = company.get('pricing_tiers_public', [])
    bmodel.append(f"- **Pricing Model / Tiers**: {company.get('pricing_model', 'Not disclosed')}{' | ' + ', '.join(pricing_tiers) if pricing_tiers else ''}")
    integrations = []
    if company.get('technology_partnerships'):
        integrations.append(f"Partners: {', '.join(company.get('technology_partnerships', []))}")
    # Named customers from products[].reference_customers
    named_customers = []
    for p in payload.get('products', []) or []:
        for c in p.get('reference_customers', []) or []:
            named_customers.append(c)
    if named_customers:
        integrations.append(f"Customers: {', '.join(named_customers)}")
    bmodel.append(f"- **Integration Partners / Named Customers**: {(' | '.join(integrations)) if integrations else 'Not disclosed'}")
    bmodel.append(f"- **Go-to-Market Motion**: {company.get('sales_motion', 'Not disclosed')}")

    # 3) Funding & Investor Profile
    funding = []
    funding.append(f"- **Total Raised**: {fmt_currency(company.get('total_raised_usd')) if company.get('total_raised_usd') else 'Not disclosed'}")
    funding.append(f"- **Latest Round**: {company.get('last_round_name', 'Not disclosed')}")
    # Funding events
    funding_events = [e for e in events if e.get('event_type') == 'funding']
    if funding_events:
        for e in funding_events:
            line = []
            rn = e.get('round_name') or 'Not disclosed'
            line.append(f"round_name: {rn}")
            line.append(f"amount_usd: {fmt_currency(e.get('amount_usd')) if e.get('amount_usd') else 'Not disclosed'}")
            investors = ", ".join(e.get('investors', []) or [])
            line.append(f"investors: {investors or 'Not disclosed'}")
            # Valuation only if explicitly present
            val = e.get('valuation_usd')
            line.append(f"valuation_usd: {fmt_currency(val) if val else 'Not disclosed'}")
            occurred = e.get('occurred_on') or e.get('event_date') or 'Not disclosed'
            line.append(f"occurred_on: {occurred}")
            funding.append(f"- " + "; ".join(line))
    else:
        funding.append(f"- No funding events disclosed")

    # 4) Growth Momentum
    growth = []
    if snapshot:
        growth.append(f"- **Headcount**: {snapshot.get('headcount_total', 'Not disclosed')}")
        growth.append(f"- **Headcount Growth %**: {snapshot.get('headcount_growth_pct', 'Not disclosed')}")
        eng = snapshot.get('engineering_openings')
        sales = snapshot.get('sales_openings')
        hiring_focus = []
        if eng is not None:
            hiring_focus.append(f"engineering_openings: {eng}")
        if sales is not None:
            hiring_focus.append(f"sales_openings: {sales}")
        growth.append(f"- **Hiring Focus**: {', '.join(hiring_focus) if hiring_focus else 'Not disclosed'}")
        geo = snapshot.get('geo_presence') or company.get('geographic_markets', [])
        growth.append(f"- **Geo Presence**: {', '.join(geo) if geo else 'Not disclosed'}")
    else:
        growth.append(f"- **Headcount**: Not disclosed")
        growth.append(f"- **Headcount Growth %**: Not disclosed")
        growth.append(f"- **Hiring Focus**: Not disclosed")
        growth.append(f"- **Geo Presence**: {', '.join(company.get('geographic_markets', [])) or 'Not disclosed'}")
    # Recent traction events
    recent_traction = []
    for e in events:
        if e.get('event_type') in ('partnership', 'product_release', 'leadership_change'):
            occurred = e.get('occurred_on') or e.get('event_date')
            title = e.get('title') or e.get('description')
            if occurred or title:
                recent_traction.append(f"{occurred or ''} - {title or ''}".strip(" -"))
    growth.append(f"- **Recent Events**: {('; '.join(recent_traction)) if recent_traction else 'Not disclosed'}")

    # 5) Visibility & Market Sentiment
    vis = []
    vis.append(f"- **News Mentions (30d)**: {visibility.get('news_mentions_30d', 'Not disclosed')}")
    vis.append(f"- **Avg Sentiment**: {visibility.get('avg_sentiment', 'Not disclosed')}")
    vis.append(f"- **GitHub Stars**: {visibility.get('github_stars', 'Not disclosed')}")
    vis.append(f"- **Glassdoor Rating**: {visibility.get('glassdoor_rating', 'Not disclosed')}")
    vis.append(f"- **Attention Trend**: {visibility.get('attention_trend', 'Not disclosed')}")

    # 6) Risks and Challenges (only use provided fields if any appear in events or company flags)
    risks_lines = []
    # Look for event tags/flags that indicate layoffs, leadership churn, regulatory/security incidents, pricing pressure
    for e in events:
        et = (e.get('event_type') or '').lower()
        if et in ('layoff', 'leadership_change', 'regulatory_incident', 'security_incident', 'pricing_change'):
            occurred = e.get('occurred_on') or e.get('event_date') or ''
            title = e.get('title') or e.get('description') or et
            risks_lines.append(f"- {occurred} {title}".strip())
    risks = "\n".join(risks_lines) if risks_lines else "Not disclosed"

    # 7) Outlook (calm perspective from available structured data only)
    outlook = []
    cats = ", ".join(company.get('categories', []) or [])
    target = ", ".join(company.get('target_customer_segments', []) or [])
    outlook.append(f"{company.get('legal_name', 'The company')} operates in {cats or 'its category'} serving {target or 'its target customers'}.")
    outlook.append("Based on available structured fields, the company appears to have a clear product focus and defined buyer profile.")

    # 8) Disclosure Gaps
    gaps = []
    if not company.get('total_raised_usd'):
        gaps.append("- Total raised not disclosed")
    if not company.get('last_disclosed_valuation_usd'):
        gaps.append("- Valuation not disclosed")
    if not visibility.get('glassdoor_rating'):
        gaps.append("- Glassdoor rating unavailable or behind login")
    if not company.get('pricing_tiers_public'):
        gaps.append("- Pricing tiers not publicly detailed")
    if not named_customers:
        gaps.append("- Named customers not publicly listed")

    # Compose dashboard
    dashboard = []
    dashboard.append(f"# {company.get('legal_name', 'Company')} Dashboard")
    dashboard.append(f"*Generated: {datetime.now().isoformat()}*")
    dashboard.append(f"*Pipeline: Structured*")
    dashboard.append("")
    dashboard.append("## Company Overview")
    dashboard.extend(overview)
    dashboard.append("")
    dashboard.append("## Business Model and GTM")
    dashboard.extend(bmodel)
    dashboard.append("")
    dashboard.append("## Funding & Investor Profile")
    dashboard.extend(funding)
    dashboard.append("")
    dashboard.append("## Growth Momentum")
    dashboard.extend(growth)
    dashboard.append("")
    dashboard.append("## Visibility & Market Sentiment")
    dashboard.extend(vis)
    dashboard.append("")
    dashboard.append("## Risks and Challenges")
    dashboard.append(risks)
    dashboard.append("")
    dashboard.append("## Outlook")
    dashboard.append(" ".join(outlook))
    dashboard.append("")
    dashboard.append("## Disclosure Gaps")
    dashboard.extend(gaps or ["- None noted"])

    return "\n".join(dashboard)

@app.get("/companies/{company_name}/comparison", response_model=ComparisonResponse)
def get_company_comparison(company_name: str):
    """Get comparison of both structured and RAG dashboards for a company"""
    # Resolved before the try block so an unknown company stays a 404 rather than
    # being re-raised as a 500 by the handler below.
    company_data = resolve_company(company_name)
    company_id = company_data.get('company_id', '')
    company_name = company_data['company_name']

    try:

        # Load structured dashboard
        structured_dashboard = None
        try:
            structured_payload = load_structured_data(company_id)
            if structured_payload:
                payload = json.loads(structured_payload)
                structured_dashboard = generate_structured_dashboard_from_payload(payload)
        except Exception as e:
            print(f"Error loading structured data: {e}")

        # Load RAG dashboard
        rag_dashboard = None
        try:
            rag_dashboard = load_rag_data(company_name)
        except Exception as e:
            print(f"Error loading RAG data: {e}")

        comparison_available = structured_dashboard is not None and rag_dashboard is not None

        return ComparisonResponse(
            company_name=company_name,
            structured_dashboard=structured_dashboard,
            rag_dashboard=rag_dashboard,
            comparison_available=comparison_available,
            generated_at=datetime.now().isoformat()
        )

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error generating comparison: {str(e)}"
        )


# ============================================================
# Utility Endpoints
# ============================================================

@app.get("/test")
def test_endpoint():
    """Simple test endpoint to verify API is working"""
    return {
        "status": "success",
        "message": "API is working correctly!",
        "timestamp": datetime.now().isoformat()
    }


if __name__ == "__main__":
    import uvicorn
    print("\n" + "="*60)
    print("Starting PE Dashboard API Server")
    print("="*60)
    print("\nRAG Pipeline: Ready ✓")
    print("\nAPI Documentation: http://localhost:8000/docs")
    print("="*60 + "\n")
    
    uvicorn.run(app, host="0.0.0.0", port=8000)