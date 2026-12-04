"""Discovery of dotted unittest ids inside the configured test root."""
from __future__ import annotations

import sys
import unittest

from . import config


def discover_test_ids() -> list[str]:
    """Return every runnable dotted test id under config.TEST_ROOT, sorted."""
    root = config.TEST_ROOT.resolve()
    if not root.is_dir():
        return []

    inserted = str(root) not in sys.path
    if inserted:
        sys.path.insert(0, str(root))
    try:
        loader = unittest.TestLoader()
        # top_level_dir=root makes package names relative to the test root.
        suite = loader.discover(
            start_dir=str(root),
            pattern=config.TEST_PATTERN,
            top_level_dir=str(root),
        )
        return sorted(case.id() for case in _iter_cases(suite))
    finally:
        if inserted:
            sys.path.remove(str(root))


def _iter_cases(suite):
    # Raw _tests list: TestSuite.__iter__ flattens callable sub-suites.
    for item in suite._tests:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_cases(item)
        elif item is not None:
            yield item
