"""SignalAnomalyForge: clean-room multimodal experimental interpretation and anomaly forensics package."""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from .multiformat_loader import DatasetBundle, FormatDecoderRegistry, SheetProfile, SourceSeries
from .trajectory_outlier_engine import AnomalyFinding, PairedComparisonSummary, SignalAnalysisEngine, WaveformProfile
from .mechanism_contract_sync import ContractAuditOutcome, ForgeSyncController, RESULT_JSON_BUDGET_BYTES

__all__ = [
    "AnomalyFinding",
    "ContractAuditOutcome",
    "DatasetBundle",
    "ForgeSyncController",
    "FormatDecoderRegistry",
    "PairedComparisonSummary",
    "RESULT_JSON_BUDGET_BYTES",
    "SheetProfile",
    "SignalAnalysisEngine",
    "SourceSeries",
    "WaveformProfile",
]
