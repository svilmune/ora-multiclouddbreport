"""Shared pytest fixtures."""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def dbx():
    """The loaded ora-dbxchecker.py module (hyphenated name, so not importable normally)."""
    spec = importlib.util.spec_from_file_location(
        "ora_dbxchecker", REPO_ROOT / "ora-dbxchecker.py"
    )
    module = importlib.util.module_from_spec(spec)
    # Must be registered before exec_module: dataclasses use `from __future__ import annotations`.
    sys.modules["ora_dbxchecker"] = module
    spec.loader.exec_module(module)
    return module
