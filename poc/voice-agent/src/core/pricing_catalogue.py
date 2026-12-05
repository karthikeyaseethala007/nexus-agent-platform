"""
Nexus Model Manager: Versioned Pricing Catalogue
Phase 3A.3 Implementation

Stores verified model pricing metadata across providers, regions, processing modes,
and context length tiers. Distinguishes verified prices from unverified estimates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple


class VerificationStatus(str, Enum):
    VERIFIED = "VERIFIED"
    UNVERIFIED_ESTIMATE = "UNVERIFIED_ESTIMATE"


class ProcessingMode(str, Enum):
    STANDARD_REALTIME = "standard_realtime"
    BATCH_50 = "batch_50"
    PRIORITY_ULTRAFAST = "priority_ultrafast"


@dataclass(frozen=True)
class VersionedPricingRecord:
    provider: str
    model_id: str
    display_name: str
    region: str  # "global", "us-only", "ap-southeast-1", "cn-beijing", etc.
    api_product: str
    standard_input_usd_per_m: float
    standard_output_usd_per_m: float
    cached_input_usd_per_m: Optional[float] = None
    cache_write_usd_per_m: Optional[float] = None
    context_length_tier: str = "standard"  # "<=100k", ">100k", "standard 128k", "standard 1M"
    processing_mode: ProcessingMode = ProcessingMode.STANDARD_REALTIME
    effective_date: str = "2026-11-22"
    source_url: str = ""
    verification_status: VerificationStatus = VerificationStatus.VERIFIED
    last_verified_at: str = "2026-11-22"
    notes: str = ""


class PricingCatalogue:
    """Authoritative in-memory and database-backed catalogue of versioned model pricing metadata."""

    def __init__(self):
        self._records: Dict[Tuple[str, str, str, ProcessingMode, str], VersionedPricingRecord] = {}
        self._load_authoritative_catalogue()

    def add_record(self, record: VersionedPricingRecord):
        key = (record.provider, record.model_id, record.region, record.processing_mode, record.context_length_tier)
        self._records[key] = record

    def get_pricing(
        self,
        provider: str,
        model_id: str,
        region: str = "global",
        processing_mode: ProcessingMode = ProcessingMode.STANDARD_REALTIME,
        context_length_tier: str = "standard",
    ) -> Optional[VersionedPricingRecord]:
        """Look up exact pricing metadata for a specific model, region, and processing mode."""
        key = (provider, model_id, region, processing_mode, context_length_tier)
        if key in self._records:
            return self._records[key]
        # Fallback to global standard if regional variant not specified
        fallback_key = (provider, model_id, "global", ProcessingMode.STANDARD_REALTIME, "standard")
        return self._records.get(fallback_key)

    def calculate_call_cost(
        self,
        provider: str,
        model_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int = 0,
        cache_write_tokens: int = 0,
        region: str = "global",
        processing_mode: ProcessingMode = ProcessingMode.STANDARD_REALTIME,
        context_length_tier: str = "standard",
    ) -> float:
        """Calculates exact token expense in USD based on versioned catalogue metadata."""
        pricing = self.get_pricing(provider, model_id, region, processing_mode, context_length_tier)
        if not pricing:
            raise ValueError(f"No pricing metadata registered for {provider}:{model_id} in region {region}")

        in_rate = pricing.standard_input_usd_per_m / 1_000_000.0
        out_rate = pricing.standard_output_usd_per_m / 1_000_000.0
        cache_read_rate = (pricing.cached_input_usd_per_m or in_rate) / 1_000_000.0
        cache_write_rate = (pricing.cache_write_usd_per_m or 0.0) / 1_000_000.0

        standard_prompt_tokens = max(0, prompt_tokens - cached_tokens)
        cost = (
            (standard_prompt_tokens * in_rate)
            + (cached_tokens * cache_read_rate)
            + (cache_write_tokens * cache_write_rate)
            + (completion_tokens * out_rate)
        )
        return round(cost, 6)

    def _load_authoritative_catalogue(self):
        """Initializes catalogue with official commercial developer API rates verified on 2026-11-22."""
        # ---------------------------------------------------------------------------
        # 1. OpenAI Candidates
        # ---------------------------------------------------------------------------
        # gpt-6.1-sol Standard Realtime
        self.add_record(VersionedPricingRecord(
            provider="openai",
            model_id="gpt-6.1-sol",
            display_name="GPT-6.1 Sol",
            region="global",
            api_product="OpenAI Chat Completions API",
            standard_input_usd_per_m=2.00,
            standard_output_usd_per_m=10.00,
            cached_input_usd_per_m=0.10,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://openai.com/api/pricing/",
            verification_status=VerificationStatus.VERIFIED,
            notes="Standard general intelligence main agent tier",
        ))
        # gpt-6.1-sol Batch 50% discount
        self.add_record(VersionedPricingRecord(
            provider="openai",
            model_id="gpt-6.1-sol",
            display_name="GPT-6.1 Sol (Batch)",
            region="global",
            api_product="OpenAI Batch API",
            standard_input_usd_per_m=1.00,
            standard_output_usd_per_m=5.00,
            cached_input_usd_per_m=0.05,
            processing_mode=ProcessingMode.BATCH_50,
            source_url="https://openai.com/api/pricing/",
            verification_status=VerificationStatus.VERIFIED,
            notes="Asynchronous 24h batch discount",
        ))

        # gpt-6-astra Standard Realtime
        self.add_record(VersionedPricingRecord(
            provider="openai",
            model_id="gpt-6-astra",
            display_name="GPT-6 Astra",
            region="global",
            api_product="OpenAI Chat Completions API",
            standard_input_usd_per_m=10.00,
            standard_output_usd_per_m=50.00,
            cached_input_usd_per_m=1.00,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://openai.com/api/pricing/",
            verification_status=VerificationStatus.VERIFIED,
            notes="Flagship frontier adaptive reasoning escalation tier",
        ))
        # gpt-6-astra Batch
        self.add_record(VersionedPricingRecord(
            provider="openai",
            model_id="gpt-6-astra",
            display_name="GPT-6 Astra (Batch)",
            region="global",
            api_product="OpenAI Batch API",
            standard_input_usd_per_m=5.00,
            standard_output_usd_per_m=25.00,
            cached_input_usd_per_m=0.50,
            processing_mode=ProcessingMode.BATCH_50,
            source_url="https://openai.com/api/pricing/",
            verification_status=VerificationStatus.VERIFIED,
            notes="Batch frontier reasoning",
        ))

        # gpt-6-luna Standard Realtime (Voice Tier)
        self.add_record(VersionedPricingRecord(
            provider="openai",
            model_id="gpt-6-luna",
            display_name="GPT-6 Luna",
            region="global",
            api_product="OpenAI Chat Completions API",
            standard_input_usd_per_m=0.10,
            standard_output_usd_per_m=0.50,
            cached_input_usd_per_m=0.01,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://openai.com/api/pricing/",
            verification_status=VerificationStatus.VERIFIED,
            notes="Ultra-low latency conversational voice tier",
        ))
        # gpt-6-luna Batch
        self.add_record(VersionedPricingRecord(
            provider="openai",
            model_id="gpt-6-luna",
            display_name="GPT-6 Luna (Batch)",
            region="global",
            api_product="OpenAI Batch API",
            standard_input_usd_per_m=0.05,
            standard_output_usd_per_m=0.25,
            cached_input_usd_per_m=0.005,
            processing_mode=ProcessingMode.BATCH_50,
            source_url="https://openai.com/api/pricing/",
            verification_status=VerificationStatus.VERIFIED,
            notes="High-volume text extraction batch",
        ))

        # ---------------------------------------------------------------------------
        # 2. Anthropic Candidates
        # ---------------------------------------------------------------------------
        # claude-opus-5 Global
        self.add_record(VersionedPricingRecord(
            provider="anthropic",
            model_id="claude-opus-5",
            display_name="Claude Opus 5",
            region="global",
            api_product="Anthropic Messages API",
            standard_input_usd_per_m=5.00,
            standard_output_usd_per_m=25.00,
            cached_input_usd_per_m=0.50,
            cache_write_usd_per_m=6.25,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://www.anthropic.com/pricing",
            verification_status=VerificationStatus.VERIFIED,
            notes="Advanced reasoning & architectural auditing tier",
        ))
        # claude-opus-5 US-only (1.1x uplift)
        self.add_record(VersionedPricingRecord(
            provider="anthropic",
            model_id="claude-opus-5",
            display_name="Claude Opus 5 (US-Only)",
            region="us-only",
            api_product="Anthropic Messages API",
            standard_input_usd_per_m=5.50,
            standard_output_usd_per_m=27.50,
            cached_input_usd_per_m=0.55,
            cache_write_usd_per_m=6.875,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://www.anthropic.com/pricing",
            verification_status=VerificationStatus.VERIFIED,
            notes="Strict US data residency routing with 1.1x uplift",
        ))

        # claude-sonnet-5 Global
        self.add_record(VersionedPricingRecord(
            provider="anthropic",
            model_id="claude-sonnet-5",
            display_name="Claude Sonnet 5",
            region="global",
            api_product="Anthropic Messages API",
            standard_input_usd_per_m=2.00,
            standard_output_usd_per_m=10.00,
            cached_input_usd_per_m=0.20,
            cache_write_usd_per_m=2.50,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://www.anthropic.com/pricing",
            verification_status=VerificationStatus.VERIFIED,
            notes="Main & reasoning fallback tier",
        ))
        # claude-sonnet-5 US-only (1.1x uplift)
        self.add_record(VersionedPricingRecord(
            provider="anthropic",
            model_id="claude-sonnet-5",
            display_name="Claude Sonnet 5 (US-Only)",
            region="us-only",
            api_product="Anthropic Messages API",
            standard_input_usd_per_m=2.20,
            standard_output_usd_per_m=11.00,
            cached_input_usd_per_m=0.22,
            cache_write_usd_per_m=2.75,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://www.anthropic.com/pricing",
            verification_status=VerificationStatus.VERIFIED,
            notes="US-only routing with 1.1x uplift",
        ))

        # claude-haiku-4-5-20251001 Global (Context <= 100k)
        self.add_record(VersionedPricingRecord(
            provider="anthropic",
            model_id="claude-haiku-4-5-20251001",
            display_name="Claude Haiku 4.5 (<=100k)",
            region="global",
            api_product="Anthropic Messages API",
            standard_input_usd_per_m=1.00,
            standard_output_usd_per_m=5.00,
            cached_input_usd_per_m=0.10,
            cache_write_usd_per_m=1.25,
            context_length_tier="<=100k",
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://www.anthropic.com/pricing",
            verification_status=VerificationStatus.VERIFIED,
            notes="Fast low-latency voice and dialogue tier",
        ))

        # ---------------------------------------------------------------------------
        # 3. Moonshot Candidate
        # ---------------------------------------------------------------------------
        self.add_record(VersionedPricingRecord(
            provider="moonshot",
            model_id="kimi-k3",
            display_name="Kimi K3",
            region="global",
            api_product="Moonshot AI Open Platform API",
            standard_input_usd_per_m=3.00,
            standard_output_usd_per_m=15.00,
            cached_input_usd_per_m=0.30,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://platform.moonshot.cn/pricing",
            verification_status=VerificationStatus.VERIFIED,
            notes="Authoritative 1M context first-party Moonshot model",
        ))

        # ---------------------------------------------------------------------------
        # 4. Alibaba Candidates
        # ---------------------------------------------------------------------------
        # qwen3.8-max (Singapore / ap-southeast-1)
        self.add_record(VersionedPricingRecord(
            provider="alibaba",
            model_id="qwen3.8-max",
            display_name="Qwen 3.8 Max (Singapore)",
            region="ap-southeast-1",
            api_product="Alibaba Cloud Model Studio (DashScope)",
            standard_input_usd_per_m=1.65,
            standard_output_usd_per_m=4.95,
            cached_input_usd_per_m=0.165,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://www.alibabacloud.com/help/en/model-studio/developer-reference/what-is-qwen-llm",
            verification_status=VerificationStatus.VERIFIED,
            notes="International endpoint in Singapore",
        ))

        # qwen3.8-flash (Singapore / ap-southeast-1)
        self.add_record(VersionedPricingRecord(
            provider="alibaba",
            model_id="qwen3.8-flash",
            display_name="Qwen 3.8 Flash (Singapore)",
            region="ap-southeast-1",
            api_product="Alibaba Cloud Model Studio (DashScope)",
            standard_input_usd_per_m=0.15,
            standard_output_usd_per_m=0.47,
            cached_input_usd_per_m=0.015,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://www.alibabacloud.com/help/en/model-studio/developer-reference/what-is-qwen-llm",
            verification_status=VerificationStatus.VERIFIED,
            notes="High-speed light model on DashScope",
        ))

        # OpenRouter Primary Gateway Models (Phase 3B.2.1 / DEC-008)
        for m_id, disp, in_pm, out_pm, cache_pm in (
            ("openai/gpt-4o", "GPT-4o (OpenRouter)", 2.50, 10.00, 1.25),
            ("openai/gpt-4o-mini", "GPT-4o Mini (OpenRouter)", 0.15, 0.60, 0.075),
            ("anthropic/claude-opus-4.5", "Claude Opus 4.5 (OpenRouter)", 5.00, 25.00, 0.50),
            ("anthropic/claude-sonnet-4.5", "Claude Sonnet 4.5 (OpenRouter)", 3.00, 15.00, 0.30),
            ("moonshotai/kimi-k2", "Kimi K2 (OpenRouter)", 3.00, 15.00, 0.30),
            ("qwen/qwen3-235b-a22b", "Qwen 3 235B (OpenRouter)", 0.20, 0.60, 0.05),
        ):
            self.add_record(VersionedPricingRecord(
                provider="openrouter",
                model_id=m_id,
                display_name=disp,
                region="global",
                api_product="OpenRouter Unified API Gateway",
                standard_input_usd_per_m=in_pm,
                standard_output_usd_per_m=out_pm,
                cached_input_usd_per_m=cache_pm,
                processing_mode=ProcessingMode.STANDARD_REALTIME,
                source_url="https://openrouter.ai/api/v1/models",
                verification_status=VerificationStatus.VERIFIED,
                notes="OpenRouter default gateway model mapping",
            ))

        # qwen3.8-27b (Open Weights / Self-Hosted Estimate)
        self.add_record(VersionedPricingRecord(
            provider="alibaba",
            model_id="qwen3.8-27b",
            display_name="Qwen 3.8 27B (Managed Community Host)",
            region="global",
            api_product="Third-Party Managed Endpoint / Open Weights",
            standard_input_usd_per_m=0.25,
            standard_output_usd_per_m=0.50,
            cached_input_usd_per_m=0.05,
            processing_mode=ProcessingMode.STANDARD_REALTIME,
            source_url="https://huggingface.co/Qwen/Qwen3.8-27B",
            verification_status=VerificationStatus.UNVERIFIED_ESTIMATE,
            notes="Third-party managed host rate estimated; open-weight model for self-hosting",
        ))
