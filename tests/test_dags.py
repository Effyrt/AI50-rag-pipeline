"""DAG structure tests.

These are static (AST-based) checks. Fully parsing the DAGs requires Airflow plus the
Google provider installed; use the local Airflow stack for that:

    docker compose -f docker/docker-compose.airflow.yml up -d
    docker compose -f docker/docker-compose.airflow.yml exec airflow \\
        airflow dags list-import-errors

What is covered here is the specific defect class that broke these DAGs in Cloud
Composer: importing modules from src/backend, which is never uploaded to the DAGs
bucket, so the imports cannot resolve at parse time.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

DAG_DIR = Path(__file__).resolve().parents[1] / "airflow" / "dags"

# Modules that only exist in src/backend and are therefore unavailable in Composer.
FORBIDDEN_IMPORT_ROOTS = {
    "scraper",
    "rag_pipeline",
    "playwright_scraper",
    "extractor_v4_bi",
    "payload_assembler",
    "models",
    "src",
}

REQUIRED_DAG_IDS = {"ai50_full_ingest_dag", "ai50_daily_refresh_dag"}


def dag_files() -> list[Path]:
    return sorted(DAG_DIR.glob("*.py"))


def module_roots(tree: ast.AST) -> set[str]:
    """Collect the top-level package of every import in a module."""
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.level == 0:
                roots.add(node.module.split(".")[0])
            elif node.level:
                roots.add(f"<relative level {node.level}>")
    return roots


def dag_kwargs(tree: ast.AST) -> list[dict[str, ast.AST]]:
    """Extract keyword arguments from every DAG(...) construction in a module."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name == "DAG":
                found.append({kw.arg: kw.value for kw in node.keywords if kw.arg})
    return found


def literal(node: ast.AST):
    try:
        return ast.literal_eval(node)
    except Exception:  # noqa: BLE001
        return None


def test_dag_directory_exists():
    assert DAG_DIR.is_dir(), f"{DAG_DIR} missing"
    assert dag_files(), "no DAG files found"


def test_duplicate_dags_directory_removed():
    """dags/ and airflow/dags/ previously held divergent copies.

    Only airflow/dags/ is uploaded by setup_composer.sh, so the other tree was dead
    code that still read as authoritative.
    """
    duplicate = Path(__file__).resolve().parents[1] / "dags"
    assert not duplicate.exists(), (
        "dags/ still exists alongside airflow/dags/ - one source of truth only"
    )


@pytest.mark.parametrize("path", dag_files(), ids=lambda p: p.name)
def test_dag_file_is_syntactically_valid(path):
    ast.parse(path.read_text(), filename=str(path))


@pytest.mark.parametrize("path", dag_files(), ids=lambda p: p.name)
def test_dag_imports_nothing_from_src_backend(path):
    """The defect that made these DAGs unrunnable in Composer."""
    tree = ast.parse(path.read_text(), filename=str(path))
    offenders = module_roots(tree) & FORBIDDEN_IMPORT_ROOTS
    assert not offenders, (
        f"{path.name} imports {sorted(offenders)}, which is not shipped to the "
        f"Composer DAGs bucket and will fail at parse time"
    )


@pytest.mark.parametrize("path", dag_files(), ids=lambda p: p.name)
def test_dag_uses_no_relative_imports(path):
    tree = ast.parse(path.read_text(), filename=str(path))
    relative = {r for r in module_roots(tree) if r.startswith("<relative")}
    assert not relative, f"{path.name} uses relative imports, unsupported in a DAGs folder"


def defines_a_dag(path: Path) -> bool:
    """True when the module constructs at least one DAG object."""
    return bool(dag_kwargs(ast.parse(path.read_text())))


def dag_ids_in(path: Path) -> list[str]:
    return [
        value
        for kwargs in dag_kwargs(ast.parse(path.read_text()))
        if (value := literal(kwargs.get("dag_id")))
    ]


@pytest.mark.parametrize("path", dag_files(), ids=lambda p: p.name)
def test_dag_module_does_not_import_another_dag_module(path):
    """Regression test for AirflowDagDuplicatedIdException.

    Airflow's DagBag collects every DAG found in a module's globals. Importing a module
    that builds a DAG at import time therefore registers that DAG a second time, and
    Airflow rejects the duplicate - taking BOTH DAGs out of service, not just one.

    Shared code must live in a module that defines no DAG (ai50_common.py).
    """
    if not defines_a_dag(path):
        pytest.skip(f"{path.name} defines no DAG")

    dag_modules = {p.stem for p in dag_files() if p != path and defines_a_dag(p)}
    offenders = module_roots(ast.parse(path.read_text())) & dag_modules

    assert not offenders, (
        f"{path.name} imports DAG-defining module(s) {sorted(offenders)}. Their DAGs "
        f"would be registered twice and Airflow would reject them as duplicate IDs. "
        f"Move shared code into ai50_common.py."
    )


def test_dag_ids_are_unique_across_files():
    """Two files declaring the same dag_id is the same duplicate-ID failure."""
    seen: dict[str, str] = {}
    for path in dag_files():
        for dag_id in dag_ids_in(path):
            assert dag_id not in seen, (
                f"dag_id '{dag_id}' declared in both {seen[dag_id]} and {path.name}"
            )
            seen[dag_id] = path.name


def test_shared_helper_module_defines_no_dag():
    """ai50_common.py exists to be importable by DAG files, so it must stay DAG-free."""
    common = DAG_DIR / "ai50_common.py"
    assert common.is_file(), "ai50_common.py missing; shared helpers have nowhere to live"
    assert not defines_a_dag(common), "ai50_common.py must not define a DAG"


def test_helper_module_is_airflowignored():
    """Documents intent and saves the DagBag parsing a file with no DAGs."""
    ignore = DAG_DIR / ".airflowignore"
    assert ignore.is_file(), ".airflowignore missing from the DAGs folder"
    assert "ai50_common.py" in ignore.read_text()


def test_required_dags_are_present():
    """Deliverable 4 names exactly these two DAGs."""
    ids = set()
    for path in dag_files():
        for kwargs in dag_kwargs(ast.parse(path.read_text())):
            value = literal(kwargs.get("dag_id"))
            if value:
                ids.add(value)
    assert REQUIRED_DAG_IDS <= ids, f"missing {REQUIRED_DAG_IDS - ids}"


def test_full_ingest_runs_once():
    """Lab 2: schedule @once."""
    tree = ast.parse((DAG_DIR / "ai50_full_ingest_dag.py").read_text())
    for kwargs in dag_kwargs(tree):
        if literal(kwargs.get("dag_id")) == "ai50_full_ingest_dag":
            assert literal(kwargs.get("schedule")) == "@once"
            return
    pytest.fail("ai50_full_ingest_dag not found")


def test_daily_refresh_runs_at_0300_utc():
    """Lab 3: schedule 0 3 * * *."""
    tree = ast.parse((DAG_DIR / "ai50_daily_refresh_dag.py").read_text())
    for kwargs in dag_kwargs(tree):
        if literal(kwargs.get("dag_id")) == "ai50_daily_refresh_dag":
            assert literal(kwargs.get("schedule")) == "0 3 * * *"
            return
    pytest.fail("ai50_daily_refresh_dag not found")


@pytest.mark.parametrize(
    "filename,expected_tasks",
    [
        (
            "ai50_full_ingest_dag.py",
            {"load_company_list", "scrape_company_pages", "store_raw_to_cloud"},
        ),
        (
            "ai50_daily_refresh_dag.py",
            {"load_company_list", "refresh_key_pages", "log_completion"},
        ),
    ],
)
def test_dag_declares_expected_tasks(filename, expected_tasks):
    """Lab 2 names load_company_list / scrape_company_pages / store_raw_to_cloud."""
    tree = ast.parse((DAG_DIR / filename).read_text())
    task_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "task_id":
                    value = literal(kw.value)
                    if value:
                        task_ids.add(value)
    assert expected_tasks <= task_ids, f"{filename} missing {expected_tasks - task_ids}"


@pytest.mark.parametrize(
    "filename",
    ["ai50_full_ingest_dag.py", "ai50_daily_refresh_dag.py"],
)
def test_heavy_work_is_delegated_to_cloud_run(filename):
    """Scraping and embedding must not run inside the Airflow worker."""
    source = (DAG_DIR / filename).read_text()
    assert "CloudRunExecuteJobOperator" in source, (
        f"{filename} does not delegate to Cloud Run; heavy work would run in-process "
        f"on the Airflow worker"
    )


# ── Run verification (ai50_common.verify_run) ──────────────────────────────────────
#
# These exercise the real verification code against a fake GCS hook. Airflow itself is
# not installed in the unit-test environment, so the one Airflow symbol verify_run uses
# (AirflowException) is provided by a stub module.

import json  # noqa: E402
import sys  # noqa: E402
import types  # noqa: E402


@pytest.fixture
def common(monkeypatch):
    class AirflowException(Exception):
        pass

    airflow = types.ModuleType("airflow")
    exceptions = types.ModuleType("airflow.exceptions")
    exceptions.AirflowException = AirflowException
    airflow.exceptions = exceptions
    monkeypatch.setitem(sys.modules, "airflow", airflow)
    monkeypatch.setitem(sys.modules, "airflow.exceptions", exceptions)
    monkeypatch.syspath_prepend(str(DAG_DIR))
    sys.modules.pop("ai50_common", None)
    import ai50_common

    yield ai50_common
    sys.modules.pop("ai50_common", None)


class FakeHook:
    def __init__(self, objects: dict[str, str]):
        self.objects = objects

    def exists(self, bucket_name, object_name):
        return object_name in self.objects

    def download(self, bucket_name, object_name):
        return self.objects[object_name].encode()


def manifest(changed=(), unchanged=(), failed=()):
    return json.dumps({"changed": list(changed), "unchanged": list(unchanged), "failed": list(failed)})


COMPANIES = [{"company_id": f"uuid-{i}", "company_name": f"Co{i}"} for i in range(4)]


def test_verify_run_reads_manifests_by_company_id(common):
    """Regression: verification looked under raw/<slug>/ and found nothing, ever."""
    run = "daily_2026-11-28"
    hook = FakeHook({
        common.run_manifest_object("uuid-0", run): manifest(changed=["careers"]),
        common.run_manifest_object("uuid-1", run): manifest(unchanged=["about", "blog"]),
        common.run_manifest_object("uuid-2", run): manifest(failed=["about", "careers", "blog"]),
        # uuid-3: no manifest - the scraper never reached it
    })
    result = common.verify_run(hook, COMPANIES, run)
    assert result["succeeded"] == 2
    assert result["failed_names"] == ["Co2", "Co3"]
    assert result["pages_changed"] == 1 and result["pages_unchanged"] == 2


def test_verify_run_fails_the_task_past_the_threshold(common):
    """A run where most companies failed must not show green."""
    with pytest.raises(sys.modules["airflow.exceptions"].AirflowException, match="threshold"):
        common.verify_run(FakeHook({}), COMPANIES, "daily_2026-11-28")


def test_connect_gcs_skips_when_credentials_missing(common, monkeypatch):
    """The credential error surfaces on first use, not on GCSHook(); it must be caught."""
    class Hook:
        def exists(self, **_):
            raise RuntimeError("DefaultCredentialsError: no credentials")

    gcs = types.ModuleType("airflow.providers.google.cloud.hooks.gcs")
    gcs.GCSHook = Hook
    for name in ("airflow.providers", "airflow.providers.google",
                 "airflow.providers.google.cloud", "airflow.providers.google.cloud.hooks"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "airflow.providers.google.cloud.hooks.gcs", gcs)
    assert common.connect_gcs() is None


@pytest.mark.parametrize(
    "filename, run_id",
    [("ai50_full_ingest_dag.py", "full_{{ ds }}"), ("ai50_daily_refresh_dag.py", "daily_{{ ds }}")],
)
def test_scraper_is_told_which_run_folder_to_write(filename, run_id):
    """Verification reads runs/<run_id>/; the scraper must be passed the same id."""
    source = (DAG_DIR / filename).read_text()
    assert '"RUN_ID"' in source
    assert run_id in source


@pytest.mark.parametrize("filename", ["ai50_full_ingest_dag.py", "ai50_daily_refresh_dag.py"])
def test_dags_do_not_look_under_slug_prefixes(filename):
    source = (DAG_DIR / filename).read_text()
    assert 'f"raw/' not in source and "company_slug(" not in source
