"""
Extractor job entry point (Cloud Run Job `ai50-extractor`), using instructor + pydantic.

Reads each company's current pages from the raw bucket, runs the 5-pass extraction,
and writes to the structured bucket:

    <company_id>.json            extractor output (Lab 5)
    payloads/<company_id>.json   assembled dashboard payload (Lab 6), which the API
                                 serves - this is the "write latest payload" step of
                                 Lab 11

Environment:
    RUN_ID          when set (the daily DAG passes daily_{{ ds }}), only companies whose
                    run manifest shows changed pages are re-extracted. Unchanged
                    companies keep their existing structured data, so a quiet day
                    costs no LLM calls.
    COMPANY_ID / COMPANY_IDS, GCP_PROJECT_ID, OPENAI_API_KEY (required)
"""
from __future__ import annotations

import os
import json
import shutil
import sys
from pathlib import Path

from .raw_store import is_current_object, run_manifest_path

SEED_PATH = Path(__file__).resolve().parents[2] / "data" / "forbes_ai50_seed.json"


def load_seed(raw_bucket) -> list:
    """The seed baked into the image, falling back to the raw bucket.

    This used to read only gs://<raw>/forbes_ai50_seed.json, an object nothing in the
    deploy scripts uploads, so the job failed with NotFound before extracting anything.
    """
    if SEED_PATH.exists():
        return json.loads(SEED_PATH.read_text())
    return json.loads(raw_bucket.blob("forbes_ai50_seed.json").download_as_text())


def target_ids(seed: list, env=os.environ) -> list:
    if env.get("COMPANY_ID"):
        return [env["COMPANY_ID"].strip()]
    if env.get("COMPANY_IDS"):
        return [cid.strip() for cid in env["COMPANY_IDS"].split(",") if cid.strip()]
    return [company["company_id"] for company in seed]


def needs_extraction(raw_bucket, company_id: str, run_id: str | None) -> tuple[bool, str]:
    """Whether this company has new content to extract in this run."""
    if not run_id:
        return True, "no RUN_ID: extracting everything"
    blob = raw_bucket.blob(run_manifest_path(company_id, run_id))
    if not blob.exists():
        return False, f"not scraped in run {run_id}"
    manifest = json.loads(blob.download_as_text())
    if not manifest.get("changed"):
        return False, f"no pages changed in run {run_id}"
    return True, f"changed: {', '.join(manifest['changed'])}"


def assemble_payload_file(structured_file: Path, company_id: str, out_dir: Path) -> Path | None:
    """Build payloads/<company_id>.json from the extractor output (Lab 6)."""
    from .payload_assembler import PayloadAssembler

    assembler = PayloadAssembler(structured_dir=structured_file.parent, output_dir=out_dir)
    payload = assembler.assemble_payload(company_id)
    if payload is None:
        return None
    assembler.save_payload(payload, company_id)
    return out_dir / f"{company_id}.json"


def main() -> int:
    """Main entry point for the extraction job. Returns a process exit code."""
    from google.cloud import storage

    from .extractor_v4_bi import EnhancedExtractor

    project_id = os.getenv("GCP_PROJECT_ID", "gen-lang-client-0653324487")
    run_id = os.getenv("RUN_ID") or None

    if not os.getenv("OPENAI_API_KEY"):
        print("❌ Error: OPENAI_API_KEY environment variable not set")
        return 1

    storage_client = storage.Client(project=project_id)
    raw_bucket = storage_client.bucket(f"{project_id}-raw-data")
    structured_bucket = storage_client.bucket(f"{project_id}-structured-data")

    forbes_seed = load_seed(raw_bucket)
    ids = target_ids(forbes_seed)
    if not ids:
        print("❌ No company IDs provided for extraction")
        return 1

    print(f"🚀 Extraction for {len(ids)} companies" + (f" (run {run_id})" if run_id else ""))

    extractor = EnhancedExtractor()
    temp_output_dir = Path("/tmp/structured")
    temp_payload_dir = Path("/tmp/payloads")
    temp_output_dir.mkdir(parents=True, exist_ok=True)
    temp_payload_dir.mkdir(parents=True, exist_ok=True)

    extracted, skipped, failed = [], [], []
    for index, company_id in enumerate(ids, start=1):
        print(f"\n📊 [{index}/{len(ids)}] {company_id}")

        go, reason = needs_extraction(raw_bucket, company_id, run_id)
        if not go:
            print(f"   ⏭️  Skipped: {reason}")
            skipped.append(company_id)
            continue

        temp_raw_dir = Path(f"/tmp/raw/{company_id}")
        if temp_raw_dir.exists():
            shutil.rmtree(temp_raw_dir)
        temp_raw_dir.mkdir(parents=True, exist_ok=True)

        # Current pages and metadata only; runs/ holds archived copies.
        blobs = [
            b for b in raw_bucket.list_blobs(prefix=f"{company_id}/")
            if is_current_object(b.name, company_id)
        ]
        if not blobs:
            print("   ❌ No scraped data found")
            failed.append(company_id)
            continue

        for blob in blobs:
            blob.download_to_filename(str(temp_raw_dir / blob.name.split("/", 1)[1]))

        try:
            output_path = extractor.extract_company(
                company_dir=temp_raw_dir,
                output_dir=temp_output_dir,
                forbes_seed=forbes_seed,
            )
            structured_bucket.blob(f"{company_id}.json").upload_from_filename(str(output_path))
            print(f"   📤 Uploaded: {company_id}.json")

            payload_path = assemble_payload_file(output_path, company_id, temp_payload_dir)
            if payload_path:
                structured_bucket.blob(f"payloads/{company_id}.json").upload_from_filename(
                    str(payload_path)
                )
                print(f"   📤 Uploaded: payloads/{company_id}.json")
            else:
                print("   ⚠️  Payload assembly failed; API will fall back to the extractor output")
            extracted.append(company_id)
        except Exception as exc:  # noqa: BLE001 - recorded per company, run continues
            # This used to re-raise, so one LLM error abandoned every company after it
            # in a single-task job covering all 50.
            print(f"   ❌ Error extracting {company_id}: {exc}")
            failed.append(company_id)

    print("\n" + "=" * 60)
    print(f"Extraction complete: {len(extracted)} extracted, {len(skipped)} skipped "
          f"(unchanged), {len(failed)} failed")
    for company_id in failed:
        print(f"  ✗ {company_id}")
    print("=" * 60)

    # Fail the job when every attempted extraction failed - that points at the job
    # (bad key, quota, broken image) rather than at individual companies.
    return 1 if failed and not extracted else 0


if __name__ == "__main__":
    sys.exit(main())
