"""Tests for visible_views config validation and TaskEditor/Drawer wiring.

Author: AtomicDonuts
"""

from __future__ import annotations

from peektabdo.config import VALID_VIEW_CODES, default_config, validate_config


def test_visible_views_defaults() -> None:
    cfg = default_config()
    assert cfg["visible_views"] == list(VALID_VIEW_CODES)


def test_visible_views_order_dedupe_and_filter() -> None:
    cfg = validate_config(
        {
            "visible_views": [
                "inbox",
                "today",
                "calendar",  # removed legacy view
                "inbox",  # duplicate
                "nonexistent",
                123,
                "trash",
            ]
        }
    )
    assert cfg["visible_views"] == ["inbox", "today", "trash"]


def test_visible_views_empty_or_invalid_falls_back() -> None:
    assert validate_config({"visible_views": []})["visible_views"] == list(VALID_VIEW_CODES)
    assert validate_config({"visible_views": ["bogus"]})["visible_views"] == list(VALID_VIEW_CODES)
    assert validate_config({"visible_views": "today"})["visible_views"] == list(VALID_VIEW_CODES)
