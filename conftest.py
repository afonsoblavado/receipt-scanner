"""
conftest.py  (project root)
-----------------------------
Root-level pytest configuration shared across the entire test suite.

WHY THIS FILE EXISTS AT THE ROOT (NOT INSIDE tests/)
─────────────────────────────────────────────────────
pytest auto-discovers conftest.py files walking up from each test file.
Placing this at the project root means:

  • Every test under tests/ (and any future subdirectory like tests/e2e/)
    inherits the marker registration and shared fixtures without needing its
    own conftest.py.
  • New test directories (e.g. tests/parsers/, tests/batch/) get the shared
    infrastructure for free — zero boilerplate to add.
  • It avoids duplicating marker definitions across multiple conftest files.

If a sub-package ever needs its own fixtures that should NOT be globally
visible, add a conftest.py inside that sub-directory.  The root conftest
remains the single source of truth for project-wide config.

WHY CONFTEST.PY OVER pytest.ini / setup.cfg / pyproject.toml
─────────────────────────────────────────────────────────────
  • pytest.ini / setup.cfg can only hold declarative config — no Python.
    As the project grows, shared fixtures (e.g. a live Vision API client, a
    temporary SQLite DB, a DeskewSettings override) will need to live
    somewhere.  conftest.py handles both today's marker registration and
    tomorrow's fixture sharing in one place.
  • This project has no pyproject.toml yet; adding one just to register a
    marker would introduce an empty build-system file.
  • conftest.py is the idiomatic pytest solution and the one most developers
    expect to find.
"""

import pytest


# ─────────────────────────────────────────────────────────────────────────────
# CUSTOM MARKERS
#
# All custom markers must be registered here to avoid:
#   PytestUnknownMarkWarning: Unknown pytest.mark.<name>
#
# To run only unit tests (skip integration):
#   pytest -m "not integration"
#
# To run only integration tests:
#   pytest -m integration
# ─────────────────────────────────────────────────────────────────────────────


def pytest_configure(config: pytest.Config) -> None:
    """Register custom pytest markers for the receipt-scanner test suite."""
    config.addinivalue_line(
        "markers",
        "integration: marks tests that require external services "
        "(Vision API credentials, real receipt images). "
        "Deselect with: pytest -m 'not integration'",
    )
