#!/bin/bash

# GCP Setup Script for AI50 RAG Pipeline
# This script sets up all necessary GCP resources

set -e

# Configuration
PROJECT_ID="gen-lang-client-0653324487"
REGION="us-central1"
ZONE="us-central1-a"

# Bucket names
RAW_BUCKET="${PROJECT_ID}-raw-data"
STRUCTURED_BUCKET="${PROJECT_ID}-structured-data"
DASHBOARD_BUCKET="${PROJECT_ID}-dashboards"

# Service names
SCRAPER_SERVICE="ai50-scraper"
EXTRACTOR_SERVICE="ai50-extractor"
DASHBOARD_SERVICE="ai50-dashboard-generator"

# Composer (Airflow) environment
COMPOSER_ENV="ai50-composer"

echo "=================================================="
echo "Setting up GCP Infrastructure for AI50 Pipeline"
echo "=================================================="
echo "Project: $PROJECT_ID"
echo "Region: $REGION"
echo ""

# Set project
echo "Setting GCP project..."
gcloud config set project $PROJECT_ID

# Enable required APIs
echo "Enabling required GCP APIs..."
gcloud services enable \
  cloudbuild.googleapis.com \
  run.googleapis.com \
  storage.googleapis.com \
  composer.googleapis.com \
  secretmanager.googleapis.com \
  aiplatform.googleapis.com

# Create GCS buckets
echo "Creating GCS buckets..."

# Create a bucket only if it does not already exist. The previous
# `gsutil mb ... 2>/dev/null || echo "already exists"` form swallowed permission and
# quota errors as well as genuine "already exists", so a failed run looked successful.
make_bucket() {
  local bucket="$1"
  if gsutil ls -b "gs://$bucket/" >/dev/null 2>&1; then
    echo "  → bucket $bucket already exists"
  else
    echo "  → creating bucket $bucket"
    gsutil mb -p "$PROJECT_ID" -c STANDARD -l "$REGION" -b on "gs://$bucket/" \
      || { echo "FATAL: failed to create bucket $bucket" >&2; exit 1; }
  fi
}

# Raw data bucket (for scraped HTML/text)
make_bucket "$RAW_BUCKET"
gsutil lifecycle set - gs://$RAW_BUCKET/ <<EOF
{
  "lifecycle": {
    "rule": [
      {
        "action": {"type": "SetStorageClass", "storageClass": "NEARLINE"},
        "condition": {"age": 90}
      }
    ]
  }
}
EOF

# Structured data bucket (for extracted JSON)
make_bucket "$STRUCTURED_BUCKET"

# Dashboard bucket (for generated dashboards)
# NOTE: deliberately NOT public. Generated dashboards are served through the
# authenticated API (or signed URLs); granting allUsers:objectViewer here would
# publish every generated dashboard to the open internet.
make_bucket "$DASHBOARD_BUCKET"

# Create Secret Manager secret for OpenAI API key
echo "Setting up Secret Manager..."
if ! gcloud secrets describe openai-api-key --project=$PROJECT_ID > /dev/null 2>&1; then
  echo "Creating OpenAI API key secret..."
  echo "Please enter your OpenAI API key:"
  read -s OPENAI_KEY
  echo -n "$OPENAI_KEY" | gcloud secrets create openai-api-key \
    --data-file=- \
    --replication-policy="automatic" \
    --project=$PROJECT_ID
else
  echo "OpenAI API key secret already exists"
fi

# Upload the seed list. The DAGs' load_company_list task and the batch jobs read
# gs://<raw>/forbes_ai50_seed.json when no local copy is available; nothing uploaded
# it before, so those reads failed with NotFound.
echo "Uploading seed list..."
gsutil cp data/forbes_ai50_seed.json "gs://$RAW_BUCKET/forbes_ai50_seed.json" \
  || { echo "FATAL: failed to upload the seed list (run from the repo root)" >&2; exit 1; }

# ── Least-privilege service accounts (roadmap T-5.3) ─────────────────────────────
#
# Every job and service previously ran as the default compute service account, which
# holds the project-wide Editor role: a bug in the scraper could have deleted the
# structured bucket or read any secret in the project. Each workload now gets its own
# identity with only the bucket and secret access it uses:
#
#   identity               raw bucket     structured bucket   openai-api-key
#   ai50-scraper-sa        read/write     -                   -
#   ai50-extractor-sa      read           read/write          read
#   ai50-rag-indexer-sa    read/write *   -                   -
#   ai50-api-sa            read **        read/write ***      read
#   ai50-ui-sa             -              -                   -
#
#   *   reads pages, writes vector_index/
#   **  downloads vector_index/ at startup
#   *** reads payloads, writes generated RAG dashboards to rag/dashboards/
#
# roles/storage.objectUser grants object read/create/overwrite/delete but no bucket
# IAM or bucket deletion. Grants are bucket-scoped, not project-wide.
echo "Creating service accounts..."

ensure_sa() {
  local sa_id="$1" display="$2"
  local email="${sa_id}@${PROJECT_ID}.iam.gserviceaccount.com"
  if gcloud iam service-accounts describe "$email" --project="$PROJECT_ID" >/dev/null 2>&1; then
    echo "  → service account $email already exists"
  else
    echo "  → creating service account $email"
    gcloud iam service-accounts create "$sa_id" \
      --display-name="$display" --project="$PROJECT_ID" \
      || { echo "FATAL: failed to create service account $sa_id" >&2; exit 1; }
  fi
}

grant_bucket() {
  local bucket="$1" sa_id="$2" role="$3"
  gcloud storage buckets add-iam-policy-binding "gs://$bucket" \
    --member="serviceAccount:${sa_id}@${PROJECT_ID}.iam.gserviceaccount.com" \
    --role="$role" --project="$PROJECT_ID" >/dev/null \
    || { echo "FATAL: failed to grant $role on $bucket to $sa_id" >&2; exit 1; }
  echo "  → $sa_id: $role on gs://$bucket"
}

grant_secret() {
  local sa_id="$1"
  gcloud secrets add-iam-policy-binding openai-api-key \
    --member="serviceAccount:${sa_id}@${PROJECT_ID}.iam.gserviceaccount.com" \
    --role="roles/secretmanager.secretAccessor" --project="$PROJECT_ID" >/dev/null \
    || { echo "FATAL: failed to grant secret access to $sa_id" >&2; exit 1; }
  echo "  → $sa_id: secretAccessor on openai-api-key"
}

ensure_sa ai50-scraper-sa     "AI50 scraper job"
ensure_sa ai50-extractor-sa   "AI50 extractor job"
ensure_sa ai50-rag-indexer-sa "AI50 RAG index builder job"
ensure_sa ai50-api-sa         "AI50 API service"
ensure_sa ai50-ui-sa          "AI50 Streamlit UI service (no data access)"

echo "Granting bucket and secret access..."
grant_bucket "$RAW_BUCKET"        ai50-scraper-sa     roles/storage.objectUser
grant_bucket "$RAW_BUCKET"        ai50-extractor-sa   roles/storage.objectViewer
grant_bucket "$STRUCTURED_BUCKET" ai50-extractor-sa   roles/storage.objectUser
grant_bucket "$RAW_BUCKET"        ai50-rag-indexer-sa roles/storage.objectUser
grant_bucket "$RAW_BUCKET"        ai50-api-sa         roles/storage.objectViewer
grant_bucket "$STRUCTURED_BUCKET" ai50-api-sa         roles/storage.objectUser
grant_secret ai50-extractor-sa
grant_secret ai50-api-sa
# ai50-ui-sa intentionally receives nothing: the UI only calls the API over HTTP.

echo ""
echo "=================================================="
echo "✅ GCP Infrastructure Setup Complete!"
echo "=================================================="
echo ""
echo "Created resources:"
echo "  📦 Raw data bucket: gs://$RAW_BUCKET"
echo "  📦 Structured data bucket: gs://$STRUCTURED_BUCKET"
echo "  📦 Dashboard bucket: gs://$DASHBOARD_BUCKET"
echo "  🔐 Secret: openai-api-key"
echo "  👤 Service accounts: ai50-{scraper,extractor,rag-indexer,api,ui}-sa"
echo ""
echo "Next steps:"
echo "  1. Build and push Docker images"
echo "  2. Deploy Cloud Run jobs"
echo "  3. Set up Cloud Composer environment"
echo "  4. Deploy Airflow DAGs"
echo ""
echo "Run: ./gcp/build_and_deploy.sh"
echo "=================================================="

