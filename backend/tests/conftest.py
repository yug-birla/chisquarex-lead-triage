import os

import pytest


def pytest_collection_modifyitems(config, items):
    """Skip integration tests when no throwaway PostgreSQL database is configured."""
    if os.environ.get("TEST_DATABASE_URL"):
        return
    skip = pytest.mark.skip(reason="TEST_DATABASE_URL not set")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
