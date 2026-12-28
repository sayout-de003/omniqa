import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "tests/acceptance"))
from proofs import chromium, live, open_page, server  # noqa: E402, F401


def pytest_configure(config):
    config.addinivalue_line("markers", "proves(id): the entry of the manifest that this test proves")


@pytest.fixture(scope="session")
def application_key():
    return "planboard"
