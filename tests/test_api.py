"""API route tests. All external calls are mocked; no credentials required."""
from __future__ import annotations

from pathlib import Path

import pytest


class TestRootEndpoint:
    def test_root_reports_healthy(self, api_client):
        r = api_client.get("/")
        assert r.status_code == 200
        assert r.json()["status"] == "operational"

    def test_root_reports_data_source(self, api_client):
        """Which data source is active must never be ambiguous."""
        body = api_client.get("/").json()
        assert "data_source" in body
        assert "local disk" in body["data_source"]  # no GCS_BUCKET_NAME in tests

    def test_root_advertises_rag_search(self, api_client):
        assert "rag_search" in api_client.get("/").json()["endpoints"]


class TestCompaniesEndpoint:
    def test_returns_all_fifty(self, api_client):
        r = api_client.get("/companies")
        assert r.status_code == 200
        assert r.json()["total_count"] == 50

    def test_company_entries_are_populated(self, api_client):
        companies = api_client.get("/companies").json()["companies"]
        first = companies[0]
        assert first["company_name"]
        assert first["company_id"]


class TestRagSearchEndpoint:
    """Lab 4 task 3: the retrieval-test endpoint."""

    def test_search_returns_hits(self, api_client):
        r = api_client.get("/rag/search", params={"q": "funding", "k": 3})
        assert r.status_code == 200
        body = r.json()
        assert body["query"] == "funding"
        assert body["hit_count"] == 3
        assert len(body["hits"]) == 3

    def test_hits_expose_source_and_score(self, api_client):
        hit = api_client.get("/rag/search", params={"q": "leadership"}).json()["hits"][0]
        assert hit["source"].startswith("http")
        assert hit["score"] is not None
        assert hit["content"]

    def test_company_filter_is_passed_through(self, api_client):
        body = api_client.get(
            "/rag/search", params={"q": "funding", "company": "Abridge"}
        ).json()
        assert body["company"] == "Abridge"
        assert body["hits"][0]["company"] == "Abridge"

    def test_empty_query_rejected(self, api_client):
        assert api_client.get("/rag/search", params={"q": "   "}).status_code == 422

    def test_missing_query_rejected(self, api_client):
        assert api_client.get("/rag/search").status_code == 422

    @pytest.mark.parametrize("k", [0, -1, 51])
    def test_out_of_range_k_rejected(self, api_client, k):
        assert api_client.get("/rag/search", params={"q": "x", "k": k}).status_code == 422


class TestStructuredDashboardEndpoint:
    def test_missing_company_returns_404_not_500(self, api_client):
        """Regression test.

        The 404 raised for a missing company was caught by a bare `except Exception`
        wrapping the whole handler and re-raised as a 500 with the 404 text embedded.
        """
        r = api_client.post(
            "/dashboard/structured", json={"company_name": "No Such Company Ltd"}
        )
        assert r.status_code == 404
        assert "not found" in r.json()["detail"].lower()

    def test_404_detail_names_the_data_source(self, api_client, monkeypatch, tmp_path):
        """A seed company with no structured data on disk: the 404 says where it looked."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "forbes_ai50_seed.json").write_text(
            (Path(__file__).resolve().parents[1] / "data" / "forbes_ai50_seed.json").read_text()
        )
        r = api_client.post("/dashboard/structured", json={"company_name": "Abridge"})
        assert r.status_code == 404
        detail = r.json()["detail"]
        assert "local disk" in detail or "GCS" in detail
        # Keyed by the seed's company_id, not by a slug of the name.
        assert "cb8d08ba-1dbb-4078-90bc-7a4fa3161905.json" in detail


class TestRagDashboardEndpoint:
    def test_generates_dashboard(self, api_client):
        r = api_client.post("/dashboard/rag", json={"company_name": "Abridge", "top_k": 5})
        assert r.status_code == 200
        body = r.json()
        assert body["company_name"] == "Abridge"
        assert "## Company Overview" in body["dashboard"]


def test_openapi_lists_rag_search(api_client):
    """The endpoint must be discoverable at /docs."""
    paths = api_client.get("/openapi.json").json()["paths"]
    assert "/rag/search" in paths
    assert "get" in paths["/rag/search"]


ABRIDGE_ID = "cb8d08ba-1dbb-4078-90bc-7a4fa3161905"


@pytest.fixture
def workdir(monkeypatch, tmp_path, repo_root):
    """Run the API against an empty data/ directory holding only the seed."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "forbes_ai50_seed.json").write_text(
        (repo_root / "data" / "forbes_ai50_seed.json").read_text()
    )
    return tmp_path


class TestCompanyKeys:
    """Structured files are keyed by the seed's company_id (UUID), never a name slug."""

    def write(self, workdir, folder, payload):
        target = workdir / "data" / folder / f"{ABRIDGE_ID}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(__import__("json").dumps(payload))

    def test_structured_dashboard_found_by_uuid(self, api_client, workdir, starter_payload_dict):
        """Regression: the endpoint looked for abridge.json and 404'd every real company."""
        self.write(workdir, "payloads", starter_payload_dict)
        r = api_client.post("/dashboard/structured", json={"company_name": "Abridge"})
        assert r.status_code == 200, r.text
        assert "## Disclosure Gaps" in r.json()["dashboard"]

    def test_name_lookup_is_case_insensitive(self, api_client, workdir, starter_payload_dict):
        self.write(workdir, "payloads", starter_payload_dict)
        r = api_client.post("/dashboard/structured", json={"company_name": "abridge"})
        assert r.status_code == 200
        assert r.json()["company_name"] == "Abridge"

    def test_extractor_output_is_accepted_when_no_payload(self, api_client, workdir, starter_payload_dict):
        raw = dict(starter_payload_dict)
        raw["company"] = raw.pop("company_record")
        self.write(workdir, "structured", raw)
        assert api_client.post("/dashboard/structured", json={"company_name": "Abridge"}).status_code == 200

    def test_assembled_payload_preferred_over_extractor_output(self, workdir):
        from src.backend import api as api_module

        self.write(workdir, "structured", {"source": "extractor"})
        self.write(workdir, "payloads", {"source": "payload"})
        assert '"payload"' in api_module.load_structured_data(ABRIDGE_ID)

    def test_companies_reports_availability_by_uuid(self, api_client, workdir, starter_payload_dict):
        self.write(workdir, "payloads", starter_payload_dict)
        companies = {c["company_name"]: c for c in api_client.get("/companies").json()["companies"]}
        assert companies["Abridge"]["structured_available"] is True
        assert companies["Anthropic"]["structured_available"] is False

    def test_comparison_unknown_company_is_404(self, api_client, workdir):
        """An unknown company used to be re-raised as a 500 by a broad except."""
        assert api_client.get("/companies/No Such Co/comparison").status_code == 404


class FakeGCS:
    """Minimal google.cloud.storage stand-in recording reads and writes."""

    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.reads = []

    def bucket(self, name):
        gcs = self

        class Blob:
            def __init__(self, path):
                self.name = path

            def exists(self):
                gcs.reads.append(self.name)
                return self.name in gcs.objects

            def download_as_text(self):
                return gcs.objects[self.name]

            def upload_from_string(self, data, content_type=None):
                gcs.objects[self.name] = data

        class Bucket:
            def blob(self, path):
                return Blob(path)

        return Bucket()


class TestGcsPaths:
    def test_reads_the_objects_the_extractor_writes(self, monkeypatch, workdir):
        """The API read structured/payloads/<id>.json, which nothing writes."""
        from src.backend import api as api_module

        gcs = FakeGCS({f"{ABRIDGE_ID}.json": '{"company": {}}'})
        monkeypatch.setenv("GCS_BUCKET_NAME", "proj-structured-data")
        monkeypatch.setattr(api_module, "get_gcs_client", lambda: gcs)

        assert api_module.load_structured_data(ABRIDGE_ID) == '{"company": {}}'
        assert gcs.reads == [f"payloads/{ABRIDGE_ID}.json", f"{ABRIDGE_ID}.json"]


class TestRagDashboardPersistence:
    def test_generated_dashboard_is_saved_and_served_by_comparison(self, api_client, workdir):
        """Nothing wrote RAG dashboards, so the comparison view's RAG column was always empty."""
        assert api_client.post("/dashboard/rag", json={"company_name": "abridge"}).status_code == 200
        assert (workdir / "data" / "rag" / "abridge_dashboard.md").exists()

        body = api_client.get("/companies/Abridge/comparison").json()
        assert body["rag_dashboard"].startswith("# Abridge")

    def test_rag_dashboard_unknown_company_is_404(self, api_client, workdir):
        assert api_client.post("/dashboard/rag", json={"company_name": "No Such Co"}).status_code == 404


class TestRagSearchCanonicalName:
    def test_company_filter_resolved_to_seed_name(self, api_client, workdir):
        """The index filter is an exact match on the seed name; 'openai' must become 'OpenAI'."""
        body = api_client.get("/rag/search", params={"q": "funding", "company": "openai"}).json()
        assert body["company"] == "OpenAI"
        assert body["hits"][0]["company"] == "OpenAI"


class TestVectorIndexHydration:
    def test_noop_without_configuration(self, tmp_path):
        from src.backend import api as api_module

        assert api_module.hydrate_vector_index(tmp_path / "vector_db") == 0

    def test_existing_local_index_is_kept(self, monkeypatch, tmp_path):
        from src.backend import api as api_module

        local = tmp_path / "vector_db"
        local.mkdir()
        (local / "chroma.sqlite3").write_text("x")
        monkeypatch.setenv("VECTOR_INDEX_BUCKET", "proj-raw-data")
        monkeypatch.setattr(api_module, "get_gcs_client", lambda: pytest.fail("must not download"))
        assert api_module.hydrate_vector_index(local) == 0


def test_similarity_conversion_is_higher_for_closer_matches():
    """Chroma returns a distance (lower = closer); the API's score must read the right way."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "rag_score_only", Path(__file__).resolve().parents[1] / "src" / "backend" / "rag_pipeline.py"
    )
    source = spec.origin
    import ast

    tree = ast.parse(Path(source).read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "distance_to_similarity")
    namespace: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), source, "exec"), namespace)
    sim = namespace["distance_to_similarity"]
    assert sim(0.0) == 1.0          # identical unit vectors
    assert sim(2.0) == 0.0          # orthogonal
    assert sim(0.4) > sim(1.3)      # closer match scores higher
