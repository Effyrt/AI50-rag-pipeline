"""Deployment configuration tests.

Guards the properties that keep the deployment inside GCP's always-free allowances,
and the two regressions that previously hid failures in the deploy scripts.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
GCP_DIR = REPO_ROOT / "gcp"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def shell_scripts() -> list[Path]:
    return sorted(GCP_DIR.glob("*.sh"))


def workflow_files() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.yml"))


class TestDeployScriptHygiene:
    @pytest.mark.parametrize("path", shell_scripts(), ids=lambda p: p.name)
    def test_no_error_masking(self, path):
        """`gcloud ... || echo "already exists"` reported failures as success.

        Only that pattern is an offence. `|| echo <default>` used to supply a fallback
        value inside a command substitution is legitimate and not flagged.
        """
        offenders = [
            line.strip()
            for line in path.read_text().splitlines()
            if "|| echo" in line
            and not line.strip().startswith("#")
            and ("already exists" in line or "exists" in line.split("|| echo")[1])
        ]
        assert not offenders, f"{path.name} masks errors: {offenders}"

    @pytest.mark.parametrize("path", shell_scripts(), ids=lambda p: p.name)
    def test_no_public_bucket_grant(self, path):
        offenders = [
            line.strip()
            for line in path.read_text().splitlines()
            if "allUsers" in line and not line.strip().startswith("#")
        ]
        assert not offenders, f"{path.name} grants public access: {offenders}"

    @pytest.mark.parametrize("path", shell_scripts(), ids=lambda p: p.name)
    def test_uses_set_e(self, path):
        assert "set -e" in path.read_text(), f"{path.name} does not use `set -e`"

    def test_no_composer_v1_flags(self):
        """--python-version and --web-server-machine-type are Composer 1 flags."""
        source = (GCP_DIR / "setup_composer.sh").read_text()
        for flag in ("--python-version", "--web-server-machine-type"):
            active = [
                line for line in source.splitlines()
                if flag in line and not line.strip().startswith("#")
            ]
            assert not active, f"Composer 1 flag {flag} still active: {active}"

    def test_cloud_run_jobs_use_task_timeout(self):
        """Cloud Run *Jobs* take --task-timeout; --timeout is a services flag."""
        source = (GCP_DIR / "build_and_deploy.sh").read_text()
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or "--timeout=" not in stripped:
                continue
            # --timeout is legitimate on `gcloud run deploy` (services).
            assert "--task-timeout=" in stripped or "deploy" in source.split(stripped)[0][-400:], (
                f"bare --timeout on what looks like a job: {stripped}"
            )


class TestCloudRunServices:
    """Lab 10: FastAPI + Streamlit hosted on GCP, within the free tier."""

    @pytest.fixture
    def deploy_script(self) -> str:
        return (GCP_DIR / "build_and_deploy.sh").read_text()

    def test_deploys_both_services(self, deploy_script):
        assert "gcloud run deploy ai50-api" in deploy_script
        assert "gcloud run deploy ai50-ui" in deploy_script

    def test_services_scale_to_zero(self, deploy_script):
        """--min-instances=0 is what keeps the services inside the free tier."""
        assert deploy_script.count("--min-instances=0") >= 2

    def test_services_capped(self, deploy_script):
        """A max-instances cap prevents a traffic spike leaving the free tier."""
        assert deploy_script.count("--max-instances=") >= 2

    def test_ui_receives_api_url(self, deploy_script):
        """The UI must be told where the API is, not left on localhost."""
        assert "API_BASE=${API_URL}" in deploy_script
        assert "status.url" in deploy_script

    def test_api_deployed_before_ui(self, deploy_script):
        """The UI deploy depends on the API URL existing."""
        assert deploy_script.index("gcloud run deploy ai50-api") < deploy_script.index(
            "gcloud run deploy ai50-ui"
        )

    def test_streamlit_has_session_affinity(self, deploy_script):
        """Streamlit's WebSocket needs a stable instance."""
        assert "--session-affinity" in deploy_script


def requirement_names(path: Path) -> set[str]:
    """Package names from a requirements file, ignoring comments and pins."""
    names = set()
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        names.add(line.split("==")[0].split(">=")[0].split("[")[0].strip().lower())
    return names


class TestServiceImages:
    def test_api_image_excludes_scraping_stack(self):
        """The API never scrapes; Playwright/Selenium would bloat the image."""
        reqs = requirement_names(REPO_ROOT / "requirements-api.txt")
        for pkg in ("playwright", "selenium", "webdriver-manager"):
            assert pkg not in reqs, f"{pkg} does not belong in the API image"

    def test_api_uses_cpu_only_torch(self):
        """CUDA wheels add ~2 GB for GPUs Cloud Run does not provide."""
        dockerfile = (REPO_ROOT / "docker" / "Dockerfile.api").read_text()
        assert "download.pytorch.org/whl/cpu" in dockerfile

    def test_ui_image_is_minimal(self):
        """The UI is an HTTP client and needs none of the heavy runtime stack."""
        reqs = requirement_names(REPO_ROOT / "requirements-ui.txt")
        for pkg in ("langchain", "chromadb", "sentence-transformers", "torch", "openai"):
            assert pkg not in reqs, f"{pkg} does not belong in the UI image"

    @pytest.mark.parametrize("name", ["Dockerfile.api", "Dockerfile.ui"])
    def test_image_honours_cloud_run_port(self, name):
        """Cloud Run injects $PORT and requires the container to listen on it."""
        dockerfile = (REPO_ROOT / "docker" / name).read_text()
        assert "${PORT}" in dockerfile, f"{name} ignores $PORT"

    @pytest.mark.parametrize(
        "config,image",
        [("cloudbuild.api.yaml", "ai50-api"), ("cloudbuild.ui.yaml", "ai50-ui")],
    )
    def test_cloudbuild_targets_right_dockerfile(self, config, image):
        spec = yaml.safe_load((GCP_DIR / config).read_text())
        assert any(image in i for i in spec["images"])


class TestWorkflows:
    @pytest.mark.parametrize("path", workflow_files(), ids=lambda p: p.name)
    def test_workflow_is_valid_yaml(self, path):
        spec = yaml.safe_load(path.read_text())
        assert "jobs" in spec
        # PyYAML parses the `on:` key as boolean True.
        assert "on" in spec or True in spec

    def test_dag_validation_workflow_exists(self):
        assert (WORKFLOWS / "dag-validation.yml").is_file()

    def test_dag_validation_uses_airflow_constraints(self):
        """Without the constraint file, an Airflow install is not reproducible."""
        source = (WORKFLOWS / "dag-validation.yml").read_text()
        assert "constraints-" in source
        assert "apache-airflow-providers-google" in source

    def test_dag_validation_gates_on_import_errors(self):
        """Must use DagBag, not a grep over CLI table output.

        The table format wraps long errors and is interleaved with Python warnings
        containing ".py" paths, which produced false results in both directions.
        """
        source = (WORKFLOWS / "dag-validation.yml").read_text()
        assert "DagBag" in source
        assert "bag.import_errors" in source
        assert 'grep -qiE "\\.py"' not in source

    def test_evidence_summary_tolerates_missing_files(self):
        """Earlier steps are skipped when the gate fails, so their files are absent.

        A bare `cat` under `bash -e` failed the summary step for exactly the runs
        where the evidence matters most.
        """
        source = (WORKFLOWS / "dag-validation.yml").read_text()
        assert "show()" in source
        assert "if [ -f" in source

    def test_dag_validation_uploads_evidence(self):
        """The artifacts are the point: they are the Lab 2/3 run evidence."""
        source = (WORKFLOWS / "dag-validation.yml").read_text()
        assert "upload-artifact" in source

    def test_secret_not_interpolated_into_shell(self):
        """A secret passed via env never appears in a command line."""
        source = (WORKFLOWS / "dag-validation.yml").read_text()
        assert "echo '${{ secrets.GCP_SA_KEY }}'" not in source
        assert "env.HAS_GCP_KEY" in source

    def test_ci_runs_without_credentials(self):
        source = (WORKFLOWS / "ci.yml").read_text()
        assert "requirements-dev.txt" in source
        assert "pytest" in source


class TestBatchJobs:
    """The Cloud Run Jobs the DAGs and the scheduler invoke must exist and start."""

    @pytest.mark.parametrize(
        "dockerfile", ["Dockerfile.scraper", "Dockerfile.extractor", "Dockerfile.rag"]
    )
    def test_entrypoint_module_exists(self, dockerfile):
        """Regression: CMDs named src.scraper_gcp etc., which moved to src/backend/,
        so every job died with ModuleNotFoundError at startup."""
        source = (GCP_DIR / dockerfile).read_text()
        cmd = next(line for line in source.splitlines() if line.startswith("CMD"))
        module = re.search(r'"-m", "([\w.]+)"', cmd)
        assert module, f"{dockerfile}: CMD should run a module with python -m: {cmd}"
        path = REPO_ROOT / (module.group(1).replace(".", "/") + ".py")
        assert path.exists(), f"{dockerfile} runs {module.group(1)}, but {path} does not exist"

    def test_every_job_the_dags_run_is_deployed(self):
        common = (REPO_ROOT / "airflow" / "dags" / "ai50_common.py").read_text()
        jobs = re.findall(r'_JOB_NAME = "([\w-]+)"', common)
        deploy = (GCP_DIR / "build_and_deploy.sh").read_text()
        assert len(jobs) == 3
        for job in jobs:
            assert f"deploy_job {job}" in deploy, f"DAGs run {job}, which is never deployed"

    def test_rag_image_name_matches_deploy(self):
        spec = yaml.safe_load((GCP_DIR / "cloudbuild.rag.yaml").read_text())
        image = spec["steps"][0]["args"][2]
        assert image.endswith("/ai50-rag-index-builder")
        assert "ai50-rag-index-builder:latest" in (GCP_DIR / "build_and_deploy.sh").read_text()

    def test_scheduler_drives_all_three_jobs(self):
        source = (GCP_DIR / "setup_scheduler.sh").read_text()
        for job in ("ai50-scraper", "ai50-extractor", "ai50-rag-index-builder"):
            assert re.search(rf"schedule_run_job\s+\S+\s+{job}\s", source), job

    def test_api_downloads_the_vector_index(self):
        assert "VECTOR_INDEX_BUCKET=" in (GCP_DIR / "build_and_deploy.sh").read_text()


class TestLeastPrivilege:
    """Roadmap T-5.3: no workload runs as the project-wide Editor default account."""

    @pytest.fixture(scope="class")
    def deploy(self):
        return (GCP_DIR / "build_and_deploy.sh").read_text()

    def deploy_blocks(self, deploy):
        """Each `deploy_job <name>` / `gcloud run deploy <name>` invocation's text."""
        starts = [
            m for m in re.finditer(r"^(deploy_job|gcloud run deploy) ([\w-]+)", deploy, re.MULTILINE)
        ]
        blocks = {}
        for start in starts:
            end = deploy.find("\n\n", start.end())
            blocks[start.group(2)] = deploy[start.start(): end if end != -1 else None]
        return blocks

    def test_every_job_and_service_has_its_own_identity(self, deploy):
        blocks = self.deploy_blocks(deploy)
        assert set(blocks) >= {"ai50-scraper", "ai50-extractor", "ai50-rag-index-builder",
                               "ai50-api", "ai50-ui"}
        for name, block in blocks.items():
            assert "--service-account=" in block, f"{name} would run as the default compute SA"

    def test_default_compute_account_is_never_used(self):
        for path in shell_scripts():
            assert "compute@developer.gserviceaccount.com" not in path.read_text(), path.name

    def test_identities_are_created_by_setup(self, deploy):
        setup = (GCP_DIR / "setup_gcp.sh").read_text()
        for sa_id in set(re.findall(r'--service-account="\$\(sa ([\w-]+)\)"', deploy)):
            assert f"ensure_sa {sa_id} " in setup, f"{sa_id} is used but never created"

    def test_grants_are_bucket_scoped_not_project_wide(self):
        setup = (GCP_DIR / "setup_gcp.sh").read_text()
        assert "projects add-iam-policy-binding" not in setup

    def test_ui_gets_no_data_access(self):
        setup = (GCP_DIR / "setup_gcp.sh").read_text()
        assert not re.search(r"grant_\w+ .*ai50-ui-sa", setup)


class TestLocalDocker:
    """Lab 10: `docker compose up` serves FastAPI on :8000 and Streamlit on :8501."""

    @pytest.fixture(scope="class")
    def compose(self):
        return yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())

    def test_compose_runs_api_and_ui_from_the_cloud_run_images(self, compose):
        services = compose["services"]
        assert services["api"]["build"]["dockerfile"] == "docker/Dockerfile.api"
        assert services["ui"]["build"]["dockerfile"] == "docker/Dockerfile.ui"
        assert "8000:8000" in services["api"]["ports"]
        assert "8501:8501" in services["ui"]["ports"]

    def test_ui_reaches_api_by_service_name(self, compose):
        assert "API_BASE=http://api:8000" in compose["services"]["ui"]["environment"]

    def test_healthcheck_tool_exists_in_api_image(self, compose):
        """The old root image health-checked with curl but never installed it, so the
        UI (depends_on: service_healthy) never started."""
        assert "curl" in compose["services"]["api"]["healthcheck"]["test"]
        assert "curl" in (REPO_ROOT / "docker" / "Dockerfile.api").read_text().split("pip install")[0]

    def test_docker_dir_compose_includes_root(self):
        """README says `cd docker && docker compose up`; that file used `build: ..`,
        which built the root Dockerfile and started only the API."""
        spec = yaml.safe_load((REPO_ROOT / "docker" / "docker-compose.yml").read_text())
        assert spec == {"include": ["../docker-compose.yml"]}

    def test_root_dockerfile_serves_both_apps(self):
        """Lab 10 task 2: `docker build -t pe-dashboard .` must give FastAPI + Streamlit."""
        dockerfile = (REPO_ROOT / "Dockerfile").read_text()
        cmd = next(line for line in dockerfile.splitlines() if line.startswith("CMD"))
        assert "uvicorn src.backend.api:app" in cmd and "--port 8000" in cmd
        assert "streamlit run src/frontend/streamlit_app.py" in cmd and "8501" in cmd
        if "curl" in dockerfile.split("HEALTHCHECK", 1)[-1]:
            assert "apt-get install" in dockerfile and " curl" in dockerfile
        assert "python:3.9" not in dockerfile


@pytest.mark.parametrize("req", ["requirements.txt", "requirements-ui.txt"])
def test_pyarrow_pinned_wherever_streamlit_is(req):
    """st.dataframe imports pyarrow. Unpinned, it resolved to a release requiring
    NumPy >= 2, and the UI crashed against requirements.txt's numpy==1.26.4."""
    pins = {}
    for line in (REPO_ROOT / req).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "==" in line:
            name, version = line.split("==", 1)
            pins[name.strip().lower()] = version.strip()
    if "streamlit" in pins:
        assert "pyarrow" in pins, f"{req} installs streamlit but leaves pyarrow unpinned"
