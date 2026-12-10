"""Backward-compatibility shim for `src.core.qualification_guardrails`."""

from __future__ import annotations

import src.core.qualification_guardrails as _canonical
from src.core.qualification_guardrails import *  # noqa: F401, F403


def __getattr__(name: str):
    return getattr(_canonical, name)


def __dir__():
    return dir(_canonical)
