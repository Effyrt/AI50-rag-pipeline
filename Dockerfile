# Single-container FastAPI + Streamlit image (Lab 10, task 2).
#
#   docker build -t pe-dashboard .
#   docker run -p 8000:8000 -p 8501:8501 --env-file .env -v "$PWD/data:/app/data" pe-dashboard
#
# `docker compose up` runs the same two apps as separate containers instead
# (docker/Dockerfile.api and docker/Dockerfile.ui, the layout deployed to Cloud Run).
#
# Previous version of this file: Python 3.9; CMD started only uvicorn, so nothing
# listened on :8501; HEALTHCHECK called curl, which was not installed, so the container
# never became healthy and the compose UI service (depends_on: service_healthy) never
# started; and it installed Playwright browsers the API and UI never use.
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# CPU-only torch first, so sentence-transformers does not pull the ~2 GB CUDA build.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.4.1

# Serving needs only the API and UI dependency sets, not the scraping stack.
COPY requirements-api.txt requirements-ui.txt /app/
RUN pip install --no-cache-dir -r requirements-api.txt -r requirements-ui.txt

COPY src/ /app/src/
COPY data/forbes_ai50_seed.json /app/data/forbes_ai50_seed.json

ENV PYTHONUNBUFFERED=1 \
    API_BASE=http://localhost:8000 \
    RAG_LLM_MODEL=gpt-4o-mini

EXPOSE 8000 8501

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -fsS http://localhost:8000/ || exit 1

# uvicorn in the background, Streamlit in the foreground as the container's main
# process (exec), so `docker stop` reaches it.
CMD ["sh", "-c", "uvicorn src.backend.api:app --host 0.0.0.0 --port 8000 & exec streamlit run src/frontend/streamlit_app.py --server.port 8501 --server.address 0.0.0.0 --server.headless true"]
