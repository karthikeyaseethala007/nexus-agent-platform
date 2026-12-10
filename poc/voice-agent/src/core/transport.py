"""
Transport provenance contracts for Nexus speech, LLM, and voice runtime components.
"""

from __future__ import annotations

from enum import Enum


class TransportMode(str, Enum):
    """Explicit transport provenance for speech engines, metrics, and benchmarks."""

    MOCK = "MOCK"
    INJECTED = "INJECTED"
    LIVE = "LIVE"


__all__ = ["TransportMode"]
