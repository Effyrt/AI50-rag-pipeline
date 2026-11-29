"""Company identity resolution: names, slugs and ids all map to the seed's company_id."""
from __future__ import annotations

import pytest

from src.backend import company_registry as reg


@pytest.fixture
def seed():
    return reg.load_seed()


def test_seed_has_fifty_unique_ids(seed):
    ids = [c["company_id"] for c in seed]
    assert len(ids) == 50
    assert len(set(ids)) == 50


@pytest.mark.parametrize("key", ["Abridge", "abridge", "ABRIDGE", "cb8d08ba-1dbb-4078-90bc-7a4fa3161905"])
def test_find_by_name_case_or_id(seed, key):
    assert reg.company_id_for(key, seed) == "cb8d08ba-1dbb-4078-90bc-7a4fa3161905"


def test_every_seed_company_round_trips_through_its_slug(seed):
    """Legacy folders named by slug (e.g. 'mistral_ai') resolve to the canonical name."""
    for company in seed:
        assert reg.display_name_for(reg.slugify(company["company_name"]), seed) == company["company_name"]


def test_every_seed_company_round_trips_through_its_id(seed):
    """The RAG indexers name each company by its folder, which is its company_id."""
    for company in seed:
        assert reg.display_name_for(company["company_id"], seed) == company["company_name"]


def test_unknown_company_is_none(seed):
    assert reg.find_company("No Such Company Ltd", seed) is None
    assert reg.company_id_for("", seed) is None


def test_unknown_folder_falls_back_to_title_case(seed):
    assert reg.display_name_for("some_folder", seed) == "Some Folder"


def test_slug_is_never_a_company_id(seed):
    """Guards the original bug: slug-keyed lookups against UUID-keyed files."""
    for company in seed:
        assert reg.slugify(company["company_name"]) != company["company_id"]
