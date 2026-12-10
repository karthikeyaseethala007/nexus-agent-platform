"""Backward-compatibility shim for `src.core.openrouter_accounting`."""

from __future__ import annotations

import src.core.openrouter_accounting as _canonical
from src.core.openrouter_accounting import *  # noqa: F401, F403


def __getattr__(name: str):
    return getattr(_canonical, name)


def __dir__():
    return dir(_canonical)
