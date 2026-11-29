"""Company identity: the one place that maps names to the keys artifacts use.

Every artifact the pipeline writes is keyed by the seed's ``company_id`` (a UUID):

    raw scrape       gs://<proj>-raw-data/<company_id>/...        data/raw/<company_id>/...
    structured JSON  gs://<proj>-structured-data/<company_id>.json data/structured/<company_id>.json
    payload          gs://<proj>-structured-data/payloads/<id>.json data/payloads/<company_id>.json

Callers, however, mostly start from a display name ("Anthropic") coming from the UI, a
CLI flag or a folder name. Several components used to derive a key from the name
themselves - a lower-cased slug - and so looked for ``anthropic.json`` next to a file
called ``3dfc89cd-....json`` and reported the company as missing. This module is the
single resolver, so that mistake cannot recur in a new call site.

Dependency-free on purpose: the API, the eval harness, the RAG indexers and the batch
jobs all import it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SEED_PATH = REPO_ROOT / "data" / "forbes_ai50_seed.json"


def slugify(name: str) -> str:
    """Filesystem-safe form of a company name.

    Used only for human-readable file names (e.g. RAG dashboard markdown), never as
    the key for scraped or structured data - those use ``company_id``.
    """
    return name.lower().replace(" ", "_").replace(".", "").replace("&", "and")


def load_seed(seed_path: Optional[Path] = None) -> list[dict]:
    """Read the Forbes AI 50 seed list.

    Read on every call rather than cached: it is a 50-entry file, and a stale cache
    would hide a seed update from a long-running API process.
    """
    path = Path(seed_path) if seed_path else DEFAULT_SEED_PATH
    data = json.loads(path.read_text())
    if isinstance(data, dict):  # tolerate {"companies": [...]}
        data = data.get("companies", [])
    return data


def find_company(key: str, seed: Optional[Iterable[dict]] = None) -> Optional[dict]:
    """Resolve a company by id, name or slug. Returns the seed record or None.

    Match order, most to least specific: exact ``company_id``; exact
    ``company_name``; case-insensitive name; slug of the name. The slug match lets a
    legacy folder name such as ``openai`` or ``mistral_ai`` resolve to the canonical
    "OpenAI" / "Mistral AI".
    """
    if not key:
        return None
    companies = list(seed) if seed is not None else load_seed()
    key = key.strip()

    for company in companies:
        if company.get("company_id") == key:
            return company
    for company in companies:
        if company.get("company_name") == key:
            return company
    folded = key.casefold()
    for company in companies:
        if (company.get("company_name") or "").casefold() == folded:
            return company
    key_slug = slugify(key)
    for company in companies:
        if slugify(company.get("company_name") or "") == key_slug:
            return company
    return None


def company_id_for(key: str, seed: Optional[Iterable[dict]] = None) -> Optional[str]:
    """The ``company_id`` for a name, slug or id, or None if not in the seed."""
    company = find_company(key, seed)
    return company.get("company_id") if company else None


def display_name_for(key: str, seed: Optional[Iterable[dict]] = None) -> str:
    """Canonical company name for a folder name, id or slug.

    The RAG index stores this name in each chunk's metadata, and retrieval filters on
    it, so indexing and querying must agree on it exactly. Falls back to a title-cased
    folder name (the old behaviour) only when the key is not in the seed.
    """
    company = find_company(key, seed)
    if company and company.get("company_name"):
        return company["company_name"]
    return key.replace("_", " ").title()
