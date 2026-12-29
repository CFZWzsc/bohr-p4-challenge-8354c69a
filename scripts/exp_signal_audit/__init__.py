"""Clean-room experimental signal interpretation, anomaly localization, and SAMPL audit suite."""
from __future__ import annotations

from .corpus_decoders import DecodedCorpus, InputState, MultiModalDecoder, SheetRole
from .evidence_contract_gate import (
    AuditOutcome,
    ContractAuditGate,
    prepare_audit_workspace,
    run_oneshot_pipeline,
    verify_audit_deliverables,
)
from .sampl_stats_engine import (
    AnalysisBundle,
    AnomalyRecord,
    CurveProfile,
    SamplAnalyticsEngine,
    SamplTuple,
)
from .selftest_suite import AdversarialSelfTestRunner

__version__ = "1.0.0"

__all__ = [
    "AdversarialSelfTestRunner",
    "AnalysisBundle",
    "AnomalyRecord",
    "AuditOutcome",
    "ContractAuditGate",
    "CurveProfile",
    "DecodedCorpus",
    "InputState",
    "MultiModalDecoder",
    "SamplAnalyticsEngine",
    "SamplTuple",
    "SheetRole",
    "__version__",
    "prepare_audit_workspace",
    "run_oneshot_pipeline",
    "verify_audit_deliverables",
]
