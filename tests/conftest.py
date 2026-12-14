import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import league_settings as ls  # noqa: E402


@pytest.fixture(autouse=True)
def _default_settings():
    """Every test starts from DEFAULT (ESPN's standard points league), never a leftover activation."""
    ls.deactivate()
    yield
    ls.deactivate()


@pytest.fixture
def top5():
    """A league with the weekly top-5 bonus point (league.toml: weekly_top_n_bonus = 5)."""
    return ls.activate(replace(ls.DEFAULT, top_n_bonus=5))
