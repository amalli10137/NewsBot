"""Curation, clustering, breaking-news detection, and brief synthesis pipeline."""

from newsbot.pipeline.breaking import BreakingGate, is_quiet_hours
from newsbot.pipeline.discovery import AccountDiscoveryEngine
from newsbot.pipeline.llm import GeminiClient
from newsbot.pipeline.synthesizer import BriefSynthesizer
from newsbot.pipeline.triage import TriageEngine

__all__ = [
    "AccountDiscoveryEngine",
    "BreakingGate",
    "BriefSynthesizer",
    "GeminiClient",
    "TriageEngine",
    "is_quiet_hours",
]
