"""Raw-data storage and delta publishing for the scraper (Labs 1 and 3).

Layout, identical on local disk (dev) and in the raw GCS bucket (prod):

    <company_id>/<page>.txt|.html           current version of each page
    <company_id>/metadata.json              current state: per-page source_url,
                                            crawled_at and content hash
    <company_id>/runs/<run_id>/             one subfolder per run (Lab 3 task 4):
        <page>.txt|.html                    pages that changed in this run
        run_manifest.json                   every page attempted and its outcome

Downstream consumers (extractor, RAG index builder) read only the top level, so they
always see the latest version of every page whichever run last changed it.

Delta refresh (roadmap T-4.6): a daily run re-scrapes only the key pages, hashes each
page's clean text, and publishes a page only when its hash differs from the one in
metadata.json. Clean text is hashed rather than HTML because HTML carries per-request
noise (CSP nonces, build ids, timestamps) that would mark every page as changed.

Every attempted company gets a run_manifest.json, even when nothing changed, so the
DAG can tell "checked, unchanged" apart from "never ran".
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional, Protocol


class RawStore(Protocol):
    def read_text(self, path: str) -> Optional[str]: ...
    def write_text(self, path: str, text: str, content_type: str = "text/plain") -> None: ...
    def upload_file(self, local_path: Path, path: str) -> None: ...


class LocalStore:
    """Raw store rooted at a local directory, e.g. data/raw (Lab 1 local dev)."""

    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir)

    def _path(self, path: str) -> Path:
        return self.base_dir / path

    def read_text(self, path: str) -> Optional[str]:
        target = self._path(path)
        return target.read_text(encoding="utf-8") if target.exists() else None

    def write_text(self, path: str, text: str, content_type: str = "text/plain") -> None:
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def upload_file(self, local_path: Path, path: str) -> None:
        target = self._path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(local_path).read_bytes())


class GCSStore:
    """Raw store backed by a GCS bucket object (google.cloud.storage.Bucket)."""

    def __init__(self, bucket):
        self.bucket = bucket

    def read_text(self, path: str) -> Optional[str]:
        blob = self.bucket.blob(path)
        return blob.download_as_text() if blob.exists() else None

    def write_text(self, path: str, text: str, content_type: str = "text/plain") -> None:
        self.bucket.blob(path).upload_from_string(text, content_type=content_type)

    def upload_file(self, local_path: Path, path: str) -> None:
        self.bucket.blob(path).upload_from_filename(str(local_path))


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text_hash(text: str) -> str:
    """Hash of a page's clean text, insensitive to whitespace-only changes."""
    normalised = re.sub(r"\s+", " ", text).strip()
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def load_metadata(store: RawStore, company_id: str) -> dict:
    """Current per-company state, or {} if the company has never been published."""
    raw = store.read_text(f"{company_id}/metadata.json")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def previous_page_urls(metadata: dict) -> dict[str, str]:
    """page_type -> the URL that page was last found at.

    Lets a delta run go straight to e.g. /company/careers found via the homepage
    footer on the full run, instead of guessing /careers again.
    """
    urls = {}
    for page in metadata.get("pages_scraped", []) or []:
        if isinstance(page, dict) and page.get("page_type") and page.get("source_url"):
            urls[page["page_type"]] = page["source_url"]
    return urls


def publish_scrape(
    store: RawStore,
    company: dict,
    scrape_dir: Path,
    scrape_result: dict,
    run_id: str,
    run_mode: str,
    attempted_pages: Iterable[str],
    crawled_at: Optional[str] = None,
) -> dict:
    """Publish one company's freshly scraped pages, uploading only what changed.

    Args:
        store: where raw data lives (LocalStore or GCSStore).
        company: the seed record (needs company_id, company_name, website).
        scrape_dir: local directory holding <page>.txt/.html from this scrape.
        scrape_result: PlaywrightScraper.scrape_company() result; its "success" maps
            page_type -> final URL.
        run_id: names this run's subfolder, e.g. "full_2025-11-07" or "daily_2026-11-28".
        run_mode: "full" publishes every scraped page; anything else ("daily")
            publishes only pages whose content hash changed.
        attempted_pages: page types this run tried to fetch.

    Returns the run manifest, which is also written to runs/<run_id>/run_manifest.json.
    """
    company_id = company["company_id"]
    crawled_at = crawled_at or utc_now()
    scrape_dir = Path(scrape_dir)
    success: dict = scrape_result.get("success", {}) or {}
    force = run_mode == "full"

    metadata = load_metadata(store, company_id)
    pages = {
        p["page_type"]: p
        for p in metadata.get("pages_scraped", []) or []
        if isinstance(p, dict) and p.get("page_type")
    }

    changed, unchanged, failed = [], [], []
    run_pages: dict[str, dict] = {}

    for page_type in attempted_pages:
        text_file = scrape_dir / f"{page_type}.txt"
        if page_type not in success or not text_file.exists():
            failed.append(page_type)
            run_pages[page_type] = {"status": "failed"}
            continue

        digest = text_hash(text_file.read_text(encoding="utf-8", errors="ignore"))
        source_url = success[page_type]
        previous = pages.get(page_type)

        if previous and previous.get("sha256") == digest and not force:
            unchanged.append(page_type)
            previous["last_checked_at"] = crawled_at
            previous["last_checked_run"] = run_id
            run_pages[page_type] = {"status": "unchanged", "source_url": source_url, "sha256": digest}
            continue

        for suffix in (".txt", ".html"):
            local = scrape_dir / f"{page_type}{suffix}"
            if local.exists():
                store.upload_file(local, f"{company_id}/{page_type}{suffix}")
                store.upload_file(local, f"{company_id}/runs/{run_id}/{page_type}{suffix}")

        changed.append(page_type)
        pages[page_type] = {
            "page_type": page_type,
            "source_url": source_url,
            "crawled_at": crawled_at,
            "sha256": digest,
            "last_changed_run": run_id,
            "last_checked_at": crawled_at,
            "last_checked_run": run_id,
        }
        run_pages[page_type] = {"status": "changed", "source_url": source_url, "sha256": digest}

    # metadata.json: current state. pages_scraped is a list of
    # {page_type, source_url, crawled_at}, the shape extractor_v4_bi.py reads for
    # provenance. The scraper used to write an integer count there, so every extracted
    # record carried an empty source_url.
    new_metadata = {
        "company_id": company_id,
        "company_name": company.get("company_name"),
        "website": company.get("website"),
        "source_url": company.get("website"),
        "crawled_at": crawled_at,
        "last_run_id": run_id,
        "pages_scraped": sorted(pages.values(), key=lambda p: p["page_type"]),
    }
    store.write_text(
        f"{company_id}/metadata.json", json.dumps(new_metadata, indent=2), "application/json"
    )

    manifest = {
        "company_id": company_id,
        "company_name": company.get("company_name"),
        "run_id": run_id,
        "run_mode": run_mode,
        "crawled_at": crawled_at,
        "changed": changed,
        "unchanged": unchanged,
        "failed": failed,
        "pages": run_pages,
    }
    store.write_text(
        f"{company_id}/runs/{run_id}/run_manifest.json",
        json.dumps(manifest, indent=2),
        "application/json",
    )
    return manifest


def run_manifest_path(company_id: str, run_id: str) -> str:
    return f"{company_id}/runs/{run_id}/run_manifest.json"


def is_current_object(name: str, company_id: str) -> bool:
    """True for <company_id>/<file> - a current page or metadata, not a run archive."""
    prefix = f"{company_id}/"
    return name.startswith(prefix) and "/" not in name[len(prefix):] and name != prefix


def is_current_page_text(blob_name: str) -> bool:
    """True for <company_id>/<page>.txt - a company's current clean-text page.

    Excludes run archives (<company_id>/runs/...), HTML, metadata, root-level objects
    such as the seed, and the vector_index/ prefix the RAG builder itself writes.
    """
    parts = blob_name.split("/")
    return (
        len(parts) == 2
        and parts[0] not in ("", "vector_index")
        and parts[1].endswith(".txt")
    )
